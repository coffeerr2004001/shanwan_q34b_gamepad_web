#!/usr/bin/env python3
"""
shanwan手柄[Q34B] Web 监控界面
通过局域网实时查看手柄状态，包括按键、摇杆、IMU数据
要求使用shanwan的usb适配器,运行在switch模式, 并使用 o+home配对.
主要程序由ai生成
"""

import asyncio
import json
import struct
import time
import threading
import math
from http.server import HTTPServer, SimpleHTTPRequestHandler
from socketserver import ThreadingMixIn
import usb.core
import usb.util
import socket
from urllib.parse import urlparse, parse_qs

# 全局状态
gamepad_state = {
    'connected': False,
    'mode': 'unknown',
    'buttons': {},
    'sticks': {
        'left': {'x': 0, 'y': 0},
        'right': {'x': 0, 'y': 0}
    },
    'triggers': {'left': 0, 'right': 0},
    'imu': {
        'available': False,
        'accel': {'x': 0, 'y': 0, 'z': 0},
        'gyro': {'x': 0, 'y': 0, 'z': 0},
        'pitch': 0,
        'roll': 0,
        'yaw': 0,
        'has_magnetometer': False
    },
    'battery': {
        'level': 0,        # 0-8 电量级别
        'percent': 0,      # 百分比估算
        'charging': False, # 是否充电
        'status': '未知'   # 文字描述
    },
    'raw_hex': ''
}

state_lock = threading.Lock()


class GamepadReader:
    """手柄读取器"""
    
    def __init__(self):
        self.device = None
        self.ep_in = None
        self.ep_out = None
        self.running = False
        self.mode = 'unknown'
        
        # 姿态融合相关
        self._pitch = 0.0
        self._roll = 0.0
        self._yaw = 0.0
        self._last_time = None
        self._alpha = 0.98  # 互补滤波陀螺仪权重
        self._gyro_offset = [0, 0, 0]
        self._calibration_samples = []
        
        # 姿态偏移量 (用于校准安装方向)
        self._pitch_offset = 0.0
        self._roll_offset = 0.0
        self._yaw_offset = 0.0
    
    def find_and_connect(self):
        """查找并连接手柄"""
        # 尝试各种模式
        devices = [
            (0x057e, 0x2009, 'switch'),   # Switch Pro Controller
            (0x045e, 0x028e, 'xbox360'),  # Xbox 360
            (0x2563, 0x0527, 'android'),  # Android
        ]
        
        for vid, pid, mode in devices:
            dev = usb.core.find(idVendor=vid, idProduct=pid)
            if dev:
                self.device = dev
                self.mode = mode
                try:
                    if dev.is_kernel_driver_active(0):
                        dev.detach_kernel_driver(0)
                except:
                    pass
                
                try:
                    dev.set_configuration()
                except:
                    pass
                
                cfg = dev.get_active_configuration()
                intf = cfg[(0, 0)]
                
                self.ep_in = usb.util.find_descriptor(
                    intf,
                    custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN
                )
                self.ep_out = usb.util.find_descriptor(
                    intf,
                    custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT
                )
                
                # Switch模式初始化
                if mode == 'switch':
                    self._init_switch()
                
                return True
        
        return False
    
    def _init_switch(self):
        """初始化Switch Pro Controller"""
        try:
            for cmd in [bytes([0x80, 0x01]), bytes([0x80, 0x02]), bytes([0x80, 0x04])]:
                self.ep_out.write(cmd + bytes(62), timeout=1000)
                time.sleep(0.1)
                try:
                    self.ep_in.read(64, timeout=200)
                except:
                    pass
        except:
            pass
    
    def read_once(self):
        """读取一次数据"""
        global gamepad_state
        
        if not self.device:
            return False
        
        try:
            data = self.ep_in.read(64, timeout=50)
            data = data.tobytes()
            
            with state_lock:
                gamepad_state['connected'] = True
                gamepad_state['mode'] = self.mode
                gamepad_state['raw_hex'] = data[:20].hex()
                
                if self.mode == 'switch':
                    self._parse_switch(data)
                elif self.mode == 'xbox360':
                    self._parse_xbox360(data)
                elif self.mode == 'android':
                    self._parse_android(data)
            
            return True
            
        except usb.core.USBTimeoutError:
            return True  # 超时不算错误
        except Exception as e:
            with state_lock:
                gamepad_state['connected'] = False
            return False
    
    def _parse_switch(self, data):
        """解析Switch Pro Controller数据"""
        if data[0] != 0x30 or len(data) < 49:
            return
        
        # 电池信息 (字节2)
        battery_byte = data[2]
        battery_level = (battery_byte >> 4) & 0x0F
        charging = bool(battery_byte & 0x10)  # bit4 = 充电中
        
        # 电量级别转换为百分比和状态
        battery_percent = min(100, battery_level * 12.5)  # 0-8 映射到 0-100
        if battery_level <= 1:
            battery_status = '电量极低'
        elif battery_level <= 3:
            battery_status = '电量低'
        elif battery_level <= 5:
            battery_status = '电量中'
        elif battery_level <= 7:
            battery_status = '电量高'
        else:
            battery_status = '电量满'
        
        if charging:
            battery_status += ' (充电中)'
        
        gamepad_state['battery'] = {
            'level': battery_level,
            'percent': round(battery_percent),
            'charging': charging,
            'status': battery_status
        }
        
        # 按键 (字节3-5)
        # Switch原始位: 0x01=Y, 0x02=X, 0x04=B, 0x08=A
        # 交换AB和XY以匹配常见手柄布局显示
        btns = data[3] | (data[4] << 8) | (data[5] << 16)
        gamepad_state['buttons'] = {
            'X': bool(btns & 0x01),  # Switch Y -> 显示X
            'Y': bool(btns & 0x02),  # Switch X -> 显示Y
            'A': bool(btns & 0x04),  # Switch B -> 显示A
            'B': bool(btns & 0x08),  # Switch A -> 显示B
            'R': bool(btns & 0x40),
            'ZR': bool(btns & 0x80),
            'MINUS': bool(btns & 0x0100),
            'PLUS': bool(btns & 0x0200),
            'RS': bool(btns & 0x0400),
            'LS': bool(btns & 0x0800),
            'HOME': bool(btns & 0x1000),
            'CAPTURE': bool(btns & 0x2000),
            'DOWN': bool(btns & 0x010000),
            'UP': bool(btns & 0x020000),
            'RIGHT': bool(btns & 0x040000),
            'LEFT': bool(btns & 0x080000),
            'L': bool(btns & 0x400000),
            'ZL': bool(btns & 0x800000),
        }
        
        # 摇杆 (字节6-11, 12位)
        lx = data[6] | ((data[7] & 0x0F) << 8)
        ly = ((data[7] >> 4) & 0x0F) | (data[8] << 4)
        rx = data[9] | ((data[10] & 0x0F) << 8)
        ry = ((data[10] >> 4) & 0x0F) | (data[11] << 4)
        
        # 转换为 -1 到 1
        gamepad_state['sticks']['left']['x'] = (lx - 2048) / 2048
        gamepad_state['sticks']['left']['y'] = (ly - 2048) / 2048
        gamepad_state['sticks']['right']['x'] = (rx - 2048) / 2048
        gamepad_state['sticks']['right']['y'] = (ry - 2048) / 2048
        
        # 扳机 (Switch没有模拟扳机,用按键代替)
        gamepad_state['triggers']['left'] = 1.0 if gamepad_state['buttons'].get('ZL') else 0.0
        gamepad_state['triggers']['right'] = 1.0 if gamepad_state['buttons'].get('ZR') else 0.0
        
        # IMU数据 (字节13-24)
        gamepad_state['imu']['available'] = True
        imu_data = data[13:25]
        accel_raw = struct.unpack('<hhh', imu_data[0:6])
        gyro_raw = struct.unpack('<hhh', imu_data[6:12])
        
        # 陀螺仪自动校准 (收集前100个样本)
        if len(self._calibration_samples) < 100:
            self._calibration_samples.append(gyro_raw)
            if len(self._calibration_samples) == 100:
                self._gyro_offset = [
                    sum(s[0] for s in self._calibration_samples) // 100,
                    sum(s[1] for s in self._calibration_samples) // 100,
                    sum(s[2] for s in self._calibration_samples) // 100,
                ]
                print(f"陀螺仪已校准: {self._gyro_offset}")
        
        # 转换为物理单位
        ax = accel_raw[0] / 4096.0  # g
        ay = accel_raw[1] / 4096.0
        az = accel_raw[2] / 4096.0
        gx = (gyro_raw[0] - self._gyro_offset[0]) / 16.4  # °/s
        gy = (gyro_raw[1] - self._gyro_offset[1]) / 16.4
        gz = (gyro_raw[2] - self._gyro_offset[2]) / 16.4
        
        gamepad_state['imu']['accel'] = {'x': round(ax, 3), 'y': round(ay, 3), 'z': round(az, 3)}
        gamepad_state['imu']['gyro'] = {'x': round(gx, 1), 'y': round(gy, 1), 'z': round(gz, 1)}
        
        # 从加速度计计算基准角度
        accel_pitch = math.atan2(ax, math.sqrt(ay*ay + az*az)) * 180 / math.pi
        accel_roll = math.atan2(ay, az) * 180 / math.pi
        
        # 时间差计算
        current_time = time.time()
        if self._last_time is None:
            dt = 0.005
        else:
            dt = current_time - self._last_time
        self._last_time = current_time
        dt = min(max(dt, 0.001), 0.1)
        
        # 互补滤波融合姿态
        self._pitch += gx * dt
        self._roll += gy * dt
        self._pitch = self._alpha * self._pitch + (1 - self._alpha) * accel_pitch
        self._roll = self._alpha * self._roll + (1 - self._alpha) * accel_roll
        
        # Yaw只能用陀螺仪积分 (无磁力计)
        self._yaw += gz * dt
        while self._yaw > 180:
            self._yaw -= 360
        while self._yaw < -180:
            self._yaw += 360
        
        # 输出时减去偏移量，使校准后的姿态相对于设定的零点
        output_pitch = self._pitch - self._pitch_offset
        output_roll = self._roll - self._roll_offset
        output_yaw = self._yaw - self._yaw_offset
        
        # 规范化Yaw到 -180 ~ 180
        while output_yaw > 180:
            output_yaw -= 360
        while output_yaw < -180:
            output_yaw += 360
        
        gamepad_state['imu']['pitch'] = round(output_pitch, 1)
        gamepad_state['imu']['roll'] = round(output_roll, 1)
        gamepad_state['imu']['yaw'] = round(output_yaw, 1)
        gamepad_state['imu']['has_magnetometer'] = False
    
    def _parse_xbox360(self, data):
        """解析Xbox 360数据"""
        if data[0] != 0x00 or len(data) < 14:
            return
        
        # 按键
        btns1, btns2 = data[2], data[3]
        gamepad_state['buttons'] = {
            'UP': bool(btns1 & 0x01),
            'DOWN': bool(btns1 & 0x02),
            'LEFT': bool(btns1 & 0x04),
            'RIGHT': bool(btns1 & 0x08),
            'START': bool(btns1 & 0x10),
            'BACK': bool(btns1 & 0x20),
            'LS': bool(btns1 & 0x40),
            'RS': bool(btns1 & 0x80),
            'LB': bool(btns2 & 0x01),
            'RB': bool(btns2 & 0x02),
            'GUIDE': bool(btns2 & 0x04),
            'A': bool(btns2 & 0x10),
            'B': bool(btns2 & 0x20),
            'X': bool(btns2 & 0x40),
            'Y': bool(btns2 & 0x80),
        }
        
        # 扳机
        gamepad_state['triggers']['left'] = data[4] / 255.0
        gamepad_state['triggers']['right'] = data[5] / 255.0
        
        # 摇杆
        lx = struct.unpack('<h', data[6:8])[0] / 32767.0
        ly = struct.unpack('<h', data[8:10])[0] / 32767.0
        rx = struct.unpack('<h', data[10:12])[0] / 32767.0
        ry = struct.unpack('<h', data[12:14])[0] / 32767.0
        
        gamepad_state['sticks']['left']['x'] = round(lx, 3)
        gamepad_state['sticks']['left']['y'] = round(-ly, 3)  # Y轴反转
        gamepad_state['sticks']['right']['x'] = round(rx, 3)
        gamepad_state['sticks']['right']['y'] = round(-ry, 3)
        
        gamepad_state['imu']['available'] = False
    
    def _parse_android(self, data):
        """解析Android模式数据"""
        if len(data) < 8:
            return
        
        # 简化解析
        gamepad_state['buttons'] = {
            'A': bool(data[6] & 0x10) if len(data) > 6 else False,
            'B': bool(data[6] & 0x20) if len(data) > 6 else False,
            'X': bool(data[6] & 0x40) if len(data) > 6 else False,
            'Y': bool(data[6] & 0x80) if len(data) > 6 else False,
        }
        
        # 摇杆
        if len(data) >= 5:
            gamepad_state['sticks']['left']['x'] = (data[1] - 128) / 128.0
            gamepad_state['sticks']['left']['y'] = (data[2] - 128) / 128.0
            gamepad_state['sticks']['right']['x'] = (data[3] - 128) / 128.0
            gamepad_state['sticks']['right']['y'] = (data[4] - 128) / 128.0
        
        gamepad_state['imu']['available'] = False
    
    def close(self):
        """关闭连接"""
        self.running = False
        try:
            self.device.attach_kernel_driver(0)
        except:
            pass
    
    def reset_imu(self):
        """重置IMU姿态 - 将当前位置设为零点，并重新校准陀螺仪"""
        # 记录当前姿态作为偏移量，使当前位置成为新的零点
        self._pitch_offset = self._pitch
        self._roll_offset = self._roll
        self._yaw_offset = self._yaw
        
        # 重置陀螺仪校准，让它重新采样
        self._calibration_samples = []
        self._gyro_offset = [0, 0, 0]
        print("IMU已重置，陀螺仪将重新校准...")
    
    def send_rumble(self, intensity):
        """发送震动命令"""
        if not self.ep_out or self.mode != 'switch':
            return False
        
        try:
            if not hasattr(self, '_rumble_counter'):
                self._rumble_counter = 0
            
            # HD Rumble 编码
            if intensity <= 0:
                rumble_data = bytes([0x00, 0x01, 0x40, 0x40, 0x00, 0x01, 0x40, 0x40])
            else:
                hf_amp = int(0x01 + intensity * 0xF7)
                lf_amp = int(0x40 + intensity * 0x3A)
                rumble_data = bytes([0x20, hf_amp, 0x50, lf_amp, 0x20, hf_amp, 0x50, lf_amp])
            
            cmd = bytes([0x10, self._rumble_counter & 0x0F]) + rumble_data
            cmd = cmd + bytes(64 - len(cmd))
            self._rumble_counter += 1
            
            self.ep_out.write(cmd, timeout=100)
            return True
        except:
            return False


# Web服务器
HTML_PAGE = '''<!DOCTYPE html>
<html lang="zh">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>shanwan手柄监控</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: linear-gradient(135deg, #0f0f1a 0%, #1a1a2e 50%, #16213e 100%);
            color: #fff;
            min-height: 100vh;
            padding: 15px;
        }
        .container { max-width: 1400px; margin: 0 auto; }
        h1 {
            text-align: center;
            margin-bottom: 15px;
            font-size: 1.8em;
            background: linear-gradient(90deg, #0ff, #0af, #f0f);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            text-shadow: 0 0 30px rgba(0,255,255,0.3);
        }
        .status-bar {
            display: flex;
            justify-content: center;
            gap: 15px;
            margin-bottom: 20px;
            flex-wrap: wrap;
        }
        .status-item {
            background: rgba(255,255,255,0.08);
            padding: 8px 18px;
            border-radius: 20px;
            font-size: 0.85em;
            backdrop-filter: blur(10px);
        }
        .status-item.connected { background: rgba(0,255,100,0.15); border: 1px solid rgba(0,255,100,0.4); }
        .status-item.disconnected { background: rgba(255,50,50,0.15); border: 1px solid rgba(255,50,50,0.4); }
        
        .main-grid {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 20px;
        }
        .panel {
            background: rgba(255,255,255,0.03);
            border-radius: 20px;
            padding: 20px;
            border: 1px solid rgba(255,255,255,0.08);
            backdrop-filter: blur(10px);
        }
        .panel h2 {
            font-size: 1em;
            margin-bottom: 15px;
            color: #0ff;
            display: flex;
            align-items: center;
            gap: 8px;
        }
        .panel-full { grid-column: 1 / -1; }
        
        /* ========== Xbox手柄外形 (SVG背景) ========== */
        .gamepad-container {
            position: relative;
            width: 100%;
            max-width: 750px;
            margin: 0 auto;
            aspect-ratio: 1295 / 864;
            background: transparent;
        }
        .gamepad-svg-bg {
            position: absolute;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            pointer-events: none;
            z-index: 0;
        }
        .gamepad-svg-bg svg {
            width: 100%;
            height: 100%;
        }
        .gamepad-controls {
            position: absolute;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            z-index: 1;
        }
        
        /* ========== Xbox 风格手柄 ========== */
        
        /* 肩键 LB/RB - 对齐SVG */
        .shoulder-btn {
            position: absolute;
            top: 14.5%;
            width: 7%;
            height: 3%;
            background: rgba(94,185,208,0.2);
            border-radius: 6px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 0.65em;
            font-weight: bold;
            color: #5eb9d0;
            border: 1px solid rgba(94,185,208,0.5);
            transition: all 0.1s;
            letter-spacing: 1px;
        }
        .shoulder-btn.pressed {
            background: rgba(16,124,16,0.7);
            color: #fff;
            border-color: #107c10;
            box-shadow: 0 0 15px rgba(16,124,16,0.6);
        }
        .shoulder-btn.left-shoulder { left: 26.5%; }
        .shoulder-btn.right-shoulder { right: 26.5%; }
        
        /* 扳机 LT/RT - 对齐SVG顶部 */
        .trigger-btn {
            position: absolute;
            top: 11%;
            width: 5%;
            height: 3.5%;
            background: rgba(94,185,208,0.15);
            border-radius: 8px 8px 4px 4px;
            overflow: hidden;
            border: 1px solid rgba(94,185,208,0.4);
        }
        .trigger-btn.left-trigger { left: 28%; }
        .trigger-btn.right-trigger { right: 28%; }
        .trigger-fill {
            position: absolute;
            bottom: 0;
            left: 0;
            right: 0;
            background: linear-gradient(0deg, #107c10, #0f9b0f);
            transition: height 0.05s;
        }
        .trigger-label {
            position: absolute;
            width: 100%;
            text-align: center;
            top: 50%;
            transform: translateY(-50%);
            font-size: 0.6em;
            font-weight: bold;
            color: #5eb9d0;
            z-index: 1;
            letter-spacing: 1px;
        }
        
        /* 左摇杆 - 对齐SVG左侧大圆 */
        .stick-area {
            position: absolute;
            width: 13.5%;
            aspect-ratio: 1;
            border-radius: 50%;
            background: transparent;
            border: none;
        }
        .stick-area.left-stick { left: 22.4%; top: 24.3%; }
        .stick-area.right-stick { left: 52.8%; top: 42.9%; }
        .stick-thumb {
            position: absolute;
            width: 55%;
            aspect-ratio: 1;
            background: radial-gradient(circle at 35% 35%, #5a5a5a, #3a3a3a);
            border-radius: 50%;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            box-shadow: 0 3px 8px rgba(0,0,0,0.5), inset 0 2px 4px rgba(255,255,255,0.1);
            transition: all 0.03s;
            border: 2px solid rgba(94,185,208,0.4);
        }
        .stick-thumb::after {
            content: '';
            position: absolute;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            width: 40%;
            aspect-ratio: 1;
            border-radius: 50%;
            background: radial-gradient(circle, #666, #444);
            border: 1px solid rgba(255,255,255,0.15);
        }
        .stick-thumb.pressed {
            background: radial-gradient(circle at 35% 35%, #107c10, #085a08);
            box-shadow: 0 0 20px rgba(16,124,16,0.5);
        }
        
        /* 十字键 - 对齐SVG十字位置 */
        .dpad {
            position: absolute;
            left: 33.2%;
            top: 44.7%;
            width: 12.5%;
            aspect-ratio: 1;
            background: transparent;
            border-radius: 0;
            border: none;
        }
        .dpad-btn {
            position: absolute;
            width: 35%;
            height: 35%;
            background: rgba(94,185,208,0.2);
            border: 1px solid rgba(94,185,208,0.4);
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 0.7em;
            color: #5eb9d0;
            transition: all 0.1s;
        }
        .dpad-btn.pressed {
            background: rgba(16,124,16,0.7);
            color: #fff;
            border-color: #107c10;
            box-shadow: 0 0 12px rgba(16,124,16,0.6);
        }
        .dpad-up { top: 0; left: 50%; transform: translateX(-50%); border-radius: 4px 4px 0 0; }
        .dpad-down { bottom: 0; left: 50%; transform: translateX(-50%); border-radius: 0 0 4px 4px; }
        .dpad-left { left: 0; top: 50%; transform: translateY(-50%); border-radius: 4px 0 0 4px; }
        .dpad-right { right: 0; top: 50%; transform: translateY(-50%); border-radius: 0 4px 4px 0; }
        .dpad-center {
            position: absolute;
            width: 35%;
            aspect-ratio: 1;
            background: rgba(30,30,40,0.9);
            border-radius: 2px;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            border: 1px solid rgba(94,185,208,0.3);
        }
        
        /* ABXY按键 - 每个按键独立定位 */
        .face-buttons {
            position: absolute;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            pointer-events: none;
        }
        .face-btn {
            position: absolute;
            width: 4.2%;
            aspect-ratio: 1;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: bold;
            font-size: 0.8em;
            border: 2px solid rgba(0,0,0,0.3);
            transition: all 0.1s;
            box-shadow: 0 3px 8px rgba(0,0,0,0.4), inset 0 2px 4px rgba(255,255,255,0.15);
            text-shadow: 0 1px 2px rgba(0,0,0,0.5);
            pointer-events: auto;
        }
        .face-btn.pressed {
            transform: scale(0.92);
            box-shadow: 0 0 20px currentColor;
        }
        /* ========== ABXY 独立位置 ========== */
        /* A按键(绿) - 下方 */
        .btn-a { 
            left: 69%;    /* ← 调整左右 */
            top: 40%;     /* ← 调整上下 */
            background: linear-gradient(145deg, #107c10, #085a08); 
            color: #4cf74c; 
        }
        /* B按键(红) - 右侧 */
        .btn-b { 
            left: 74.5%;  /* ← 调整左右 */
            top: 31.6%;     /* ← 调整上下 */
            background: linear-gradient(145deg, #b71c1c, #8b1515); 
            color: #ff6b6b; 
        }
        /* X按键(蓝) - 左侧 */
        .btn-x { 
            left: 63.5%;  /* ← 调整左右 */
            top: 31.6%;     /* ← 调整上下 */
            background: linear-gradient(145deg, #1565c0, #0d47a1); 
            color: #64b5f6; 
        }
        /* Y按键(黄) - 上方 */
        .btn-y { 
            left: 69%;    /* ← 调整左右 */
            top: 22.6%;     /* ← 调整上下 */
            background: linear-gradient(145deg, #f9a825, #c78800); 
            color: #fff59d; 
        }
        .btn-a.pressed { background: linear-gradient(145deg, #4caf50, #107c10); }
        .btn-b.pressed { background: linear-gradient(145deg, #f44336, #b71c1c); }
        .btn-x.pressed { background: linear-gradient(145deg, #2196f3, #1565c0); }
        .btn-y.pressed { background: linear-gradient(145deg, #ffeb3b, #f9a825); }
        
        /* 中间按键 - 对齐SVG Xbox Logo */
        .center-buttons {
            position: absolute;
            top: 31.2%;
            left: 49.6%;
            transform: translateX(-50%);
            display: flex;
            gap: 6px;
            align-items: center;
        }
        .center-btn {
            padding: 4px 8px;
            background: rgba(94,185,208,0.2);
            border-radius: 10px;
            font-size: 0.45em;
            font-weight: bold;
            color: #5eb9d0;
            border: 1px solid rgba(94,185,208,0.4);
            transition: all 0.1s;
            letter-spacing: 0.5px;
        }
        .center-btn.pressed {
            background: rgba(16,124,16,0.7);
            color: #fff;
            border-color: #107c10;
        }
        /* Xbox按钮 - 中心Logo */
        .home-btn {
            width: 32px;
            height: 32px;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 1em;
            font-weight: bold;
            background: transparent;
            border: none;
            color: #5eb9d0;
        }
        .home-btn.pressed {
            background: rgba(16,124,16,0.8);
            color: #fff;
            border: 2px solid #107c10;
            box-shadow: 0 0 25px rgba(16,124,16,0.8);
        }
        
        /* ========== IMU 3D显示 ========== */
        .imu-display {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 20px;
            align-items: start;
        }
        /* 3D正方体容器 */
        .cube-container {
            perspective: 600px;
            width: 200px;
            height: 200px;
            margin: 0 auto;
        }
        .cube {
            width: 100px;
            height: 100px;
            position: relative;
            transform-style: preserve-3d;
            transition: transform 0.05s ease-out;
            margin: 50px;
        }
        .cube-face {
            position: absolute;
            width: 100px;
            height: 100px;
            border: 2px solid rgba(255,255,255,0.3);
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 1.5em;
            font-weight: bold;
            color: rgba(255,255,255,0.8);
        }
        .cube-front {
            background: rgba(0,150,255,0.7);
            transform: translateZ(50px);
        }
        .cube-back {
            background: rgba(255,100,0,0.7);
            transform: translateZ(-50px) rotateY(180deg);
        }
        .cube-top {
            background: rgba(0,255,100,0.7);
            transform: rotateX(90deg) translateZ(50px);
        }
        .cube-bottom {
            background: rgba(255,0,100,0.7);
            transform: rotateX(-90deg) translateZ(50px);
        }
        .cube-left {
            background: rgba(255,255,0,0.7);
            transform: rotateY(-90deg) translateZ(50px);
        }
        .cube-right {
            background: rgba(100,0,255,0.7);
            transform: rotateY(90deg) translateZ(50px);
        }
        .imu-angles {
            margin-top: 20px;
            text-align: center;
            font-family: monospace;
            font-size: 1.1em;
        }
        .imu-angles span { color: #0ff; font-weight: bold; }
        
        /* IMU数据面板 */
        .imu-data-panel {
            display: grid;
            gap: 15px;
        }
        .imu-data-section {
            background: rgba(0,0,0,0.2);
            padding: 12px;
            border-radius: 10px;
            border-left: 3px solid #0ff;
        }
        .imu-data-section h4 {
            font-size: 0.8em;
            color: #888;
            margin-bottom: 8px;
        }
        .imu-bar-container {
            display: flex;
            align-items: center;
            margin: 5px 0;
            gap: 8px;
        }
        .imu-bar-label {
            width: 20px;
            font-size: 0.8em;
            color: #666;
        }
        .imu-bar {
            flex: 1;
            height: 8px;
            background: rgba(100,100,100,0.3);
            border-radius: 4px;
            position: relative;
            overflow: hidden;
        }
        .imu-bar-fill {
            position: absolute;
            top: 0;
            height: 100%;
            border-radius: 4px;
            transition: all 0.08s;
        }
        .imu-bar-fill.positive { left: 50%; background: linear-gradient(90deg, #0aa, #0ff); }
        .imu-bar-fill.negative { right: 50%; background: linear-gradient(-90deg, #a0a, #f0f); }
        .imu-bar-center {
            position: absolute;
            left: 50%;
            top: 0;
            bottom: 0;
            width: 2px;
            background: rgba(255,255,255,0.3);
            transform: translateX(-50%);
        }
        .imu-bar-value {
            width: 55px;
            text-align: right;
            font-family: monospace;
            font-size: 0.75em;
            color: #0ff;
        }
        
        .imu-unavailable {
            text-align: center;
            padding: 40px;
            color: #555;
        }
        .imu-unavailable p { margin-top: 10px; font-size: 0.85em; }
        
        /* 原始数据 */
        .raw-data {
            font-family: 'Courier New', monospace;
            font-size: 0.75em;
            background: rgba(0,0,0,0.4);
            padding: 12px;
            border-radius: 8px;
            word-break: break-all;
            color: #0f0;
            border: 1px solid rgba(0,255,0,0.2);
        }
        
        @media (max-width: 900px) {
            .main-grid { grid-template-columns: 1fr; }
            .gamepad-container { max-width: 100%; }
            .imu-display { grid-template-columns: 1fr; }
        }
    </style>
</head>
<body>
    <div class="container">
        <h1>🎮 shanwan手柄监控</h1>
        
        <div class="status-bar">
            <div class="status-item" id="connection-status">连接中...</div>
            <div class="status-item" id="mode-status">模式: --</div>
            <div class="status-item" id="battery-status">🔋 --</div>
            <div class="status-item" id="fps-status">FPS: --</div>
        </div>
        
        <div class="main-grid">
            <!-- 手柄可视化 -->
            <div class="panel panel-full">
                <h2>🎮 手柄状态</h2>
                <div class="gamepad-container" id="gamepad">
                    <!-- Xbox手柄SVG背景 -->
                    <div class="gamepad-svg-bg">
                        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1295 864">
                            <path d="M 275 149 L 268 162 L 268 164 L 266 167 L 266 169 L 264 172 L 263 176 L 250 190 L 241 203 L 239 208 L 237 210 L 226 232 L 226 234 L 222 241 L 222 243 L 220 246 L 220 248 L 218 251 L 218 253 L 214 261 L 213 266 L 211 269 L 191 331 L 172 400 L 150 489 L 137 551 L 131 588 L 127 625 L 126 641 L 126 671 L 127 683 L 131 704 L 138 722 L 140 724 L 141 727 L 147 735 L 159 746 L 165 750 L 168 751 L 170 753 L 176 756 L 178 756 L 183 759 L 192 762 L 210 766 L 219 767 L 242 767 L 255 765 L 275 759 L 301 746 L 328 727 L 364 696 L 390 671 L 419 645 L 442 627 L 451 621 L 454 620 L 456 618 L 468 612 L 470 612 L 473 610 L 496 604 L 526 600 L 580 597 L 698 597 L 740 599 L 762 601 L 782 604 L 803 609 L 806 611 L 811 612 L 823 618 L 825 620 L 828 621 L 840 629 L 853 639 L 874 657 L 932 711 L 959 733 L 978 746 L 981 747 L 983 749 L 999 757 L 1001 757 L 1009 761 L 1019 764 L 1037 767 L 1060 767 L 1074 765 L 1090 761 L 1096 758 L 1098 758 L 1101 756 L 1103 756 L 1111 752 L 1124 743 L 1133 734 L 1136 730 L 1143 718 L 1143 716 L 1145 713 L 1150 696 L 1153 672 L 1153 641 L 1149 596 L 1143 557 L 1133 507 L 1123 464 L 1107 400 L 1085 321 L 1069 272 L 1067 269 L 1065 261 L 1063 258 L 1063 256 L 1061 253 L 1061 251 L 1059 248 L 1059 246 L 1057 243 L 1057 241 L 1038 203 L 1029 190 L 1015 174 L 1015 172 L 1013 169 L 1013 167 L 1011 164 L 1011 162 L 1006 152 L 1000 144 L 988 134 L 982 130 L 979 129 L 977 127 L 968 123 L 966 121 L 962 119 L 960 119 L 944 111 L 942 111 L 939 109 L 937 109 L 934 107 L 902 97 L 873 90 L 851 86 L 838 86 L 833 87 L 824 90 L 810 97 L 808 99 L 803 101 L 801 103 L 790 108 L 780 109 L 500 109 L 489 108 L 478 103 L 476 101 L 471 99 L 469 97 L 455 90 L 453 90 L 447 87 L 442 86 L 429 86 L 407 90 L 374 98 L 351 105 L 348 107 L 340 109 L 337 111 L 335 111 L 297 130 L 282 141 Z" fill="none" stroke="#5eb9d0" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
                            <path d="M 238 760 L 246 757 L 249 755 L 251 755 L 256 752 L 258 752 L 262 750 L 264 748 L 271 745 L 276 741 L 279 740 L 301 724 L 328 701 L 382 649 L 404 629 L 428 610 L 440 602 L 443 601 L 445 599 L 455 594 L 457 594 L 460 592 L 469 589 L 497 583 L 537 579 L 584 577 L 694 577 L 741 579 L 774 582 L 793 585 L 810 589 L 819 592 L 822 594 L 824 594 L 836 600 L 841 604 L 847 607 L 874 628 L 894 646 L 948 698 L 982 727 L 1005 743 L 1015 748 L 1017 750 L 1021 752 L 1023 752 L 1030 756 L 1038 758 L 1041 760 L 1038 761 L 1030 760 L 1013 756 L 1010 754 L 1008 754 L 1002 751 L 1000 751 L 990 746 L 988 744 L 983 742 L 978 738 L 975 737 L 961 727 L 939 709 L 908 681 L 883 657 L 860 637 L 839 621 L 833 617 L 830 616 L 828 614 L 823 612 L 819 609 L 817 609 L 812 606 L 810 606 L 804 603 L 778 597 L 741 593 L 699 591 L 581 591 L 539 593 L 517 595 L 496 598 L 479 602 L 467 606 L 451 614 L 449 616 L 446 617 L 420 636 L 397 656 L 373 679 L 340 709 L 323 723 L 304 737 L 301 738 L 291 745 L 279 751 L 277 751 L 272 754 L 263 757 L 250 760 L 242 761 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <path d="M 243 212 L 251 203 L 266 191 L 272 188 L 277 184 L 282 182 L 284 180 L 304 170 L 306 170 L 318 164 L 320 164 L 323 162 L 328 161 L 334 158 L 336 158 L 339 156 L 367 147 L 402 138 L 418 136 L 429 137 L 440 142 L 444 145 L 456 156 L 489 189 L 511 213 L 523 223 L 529 226 L 531 228 L 545 234 L 560 237 L 590 239 L 688 239 L 709 238 L 725 236 L 742 231 L 750 227 L 766 215 L 799 181 L 799 180 L 834 146 L 844 139 L 850 137 L 857 136 L 870 137 L 890 141 L 931 153 L 937 156 L 939 156 L 948 159 L 951 161 L 956 162 L 966 167 L 968 167 L 1002 184 L 1004 186 L 1007 187 L 1020 196 L 1032 207 L 1036 212 L 1049 238 L 1049 240 L 1052 245 L 1052 247 L 1054 250 L 1054 252 L 1056 255 L 1056 257 L 1060 265 L 1062 273 L 1064 276 L 1079 322 L 1100 397 L 1115 456 L 1124 494 L 1135 546 L 1143 596 L 1146 625 L 1147 641 L 1147 671 L 1146 682 L 1142 703 L 1140 709 L 1138 712 L 1138 714 L 1134 722 L 1129 729 L 1119 739 L 1111 745 L 1106 747 L 1102 750 L 1100 750 L 1095 753 L 1083 757 L 1074 759 L 1060 761 L 1049 759 L 1033 754 L 1028 751 L 1026 751 L 1014 745 L 1012 743 L 1009 742 L 1007 740 L 1004 739 L 995 733 L 978 720 L 958 703 L 891 639 L 874 624 L 852 607 L 840 599 L 822 590 L 807 585 L 788 581 L 765 578 L 741 576 L 693 574 L 587 574 L 525 577 L 486 582 L 469 586 L 457 590 L 439 599 L 420 612 L 398 630 L 374 652 L 334 691 L 301 720 L 275 739 L 272 740 L 265 745 L 251 752 L 249 752 L 246 754 L 234 758 L 220 761 L 211 760 L 193 756 L 187 754 L 184 752 L 182 752 L 170 746 L 168 744 L 165 743 L 161 740 L 150 729 L 147 725 L 146 722 L 144 720 L 141 714 L 141 712 L 139 709 L 135 695 L 132 672 L 132 641 L 134 614 L 137 589 L 143 552 L 156 490 L 177 405 L 188 364 L 201 319 L 214 279 L 216 276 L 218 268 L 220 265 L 221 260 L 223 257 L 223 255 L 225 252 L 225 250 L 227 247 L 227 245 L 231 238 L 231 236 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <!-- 左摇杆圆圈 -->
                            <path d="M 502 384 L 489 386 L 476 390 L 464 396 L 455 402 L 446 410 L 440 417 L 434 426 L 428 438 L 423 456 L 422 464 L 422 476 L 425 493 L 428 502 L 434 514 L 441 524 L 454 537 L 464 544 L 476 550 L 485 553 L 502 556 L 514 556 L 527 554 L 537 551 L 540 549 L 542 549 L 552 544 L 561 538 L 570 530 L 576 523 L 582 514 L 588 502 L 593 484 L 594 476 L 594 464 L 591 447 L 585 431 L 583 429 L 581 424 L 576 417 L 562 403 L 552 396 L 540 390 L 531 387 L 515 384 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <!-- 十字键 -->
                            <path d="M 497 389 L 518 389 L 529 391 L 531 393 L 531 438 L 533 443 L 535 445 L 539 447 L 585 447 L 587 449 L 589 459 L 589 481 L 586 492 L 540 493 L 535 495 L 533 497 L 531 501 L 531 547 L 529 549 L 519 551 L 498 551 L 486 548 L 485 502 L 483 497 L 481 495 L 477 493 L 431 493 L 429 491 L 427 481 L 427 459 L 430 448 L 476 447 L 481 445 L 483 443 L 485 439 L 485 393 L 487 391 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <!-- 右摇杆圆圈 -->
                            <path d="M 762 372 L 745 376 L 742 378 L 740 378 L 728 384 L 718 391 L 706 403 L 699 413 L 693 425 L 689 438 L 687 451 L 687 462 L 688 471 L 693 489 L 699 501 L 706 511 L 718 523 L 722 526 L 737 535 L 739 535 L 742 537 L 751 540 L 761 542 L 784 542 L 794 540 L 803 537 L 806 535 L 808 535 L 814 532 L 816 530 L 819 529 L 826 524 L 840 510 L 845 503 L 847 498 L 849 496 L 850 492 L 853 487 L 855 481 L 858 465 L 858 450 L 854 430 L 852 427 L 852 425 L 850 422 L 849 418 L 847 416 L 845 411 L 839 403 L 827 391 L 819 385 L 816 384 L 814 382 L 808 379 L 806 379 L 803 377 L 794 374 L 784 372 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <path d="M 771 406 L 759 408 L 747 413 L 741 417 L 732 426 L 726 436 L 726 438 L 724 441 L 722 450 L 722 464 L 723 469 L 728 482 L 732 488 L 741 497 L 747 501 L 758 506 L 768 508 L 776 508 L 787 506 L 800 500 L 803 498 L 814 487 L 820 476 L 823 465 L 823 449 L 820 438 L 816 430 L 813 426 L 804 417 L 800 414 L 790 409 L 783 407 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <!-- ABXY按键 -->
                            <path d="M 912 332 L 905 334 L 896 339 L 888 347 L 884 353 L 884 355 L 881 361 L 880 367 L 880 375 L 882 384 L 884 387 L 884 389 L 888 395 L 896 403 L 899 405 L 911 410 L 918 411 L 928 410 L 937 407 L 939 405 L 945 402 L 953 393 L 957 385 L 959 378 L 959 364 L 957 357 L 953 349 L 950 345 L 942 338 L 932 333 L 928 332 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <path d="M 710 270 L 706 271 L 700 274 L 693 280 L 688 289 L 687 293 L 687 302 L 690 311 L 698 320 L 703 323 L 709 325 L 720 325 L 724 324 L 733 319 L 736 316 L 740 310 L 742 304 L 742 291 L 738 282 L 731 275 L 728 273 L 720 270 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <path d="M 560 270 L 551 273 L 548 275 L 541 282 L 537 291 L 537 304 L 539 310 L 541 313 L 549 321 L 558 325 L 570 325 L 578 322 L 587 314 L 591 306 L 592 302 L 592 294 L 591 289 L 587 281 L 582 276 L 573 271 L 569 270 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <path d="M 985 259 L 981 260 L 978 262 L 976 262 L 969 266 L 961 274 L 957 280 L 957 282 L 955 285 L 953 293 L 953 303 L 956 314 L 960 321 L 969 330 L 980 336 L 990 338 L 1001 337 L 1005 336 L 1008 334 L 1010 334 L 1018 329 L 1026 320 L 1030 312 L 1032 305 L 1032 292 L 1031 287 L 1026 276 L 1020 269 L 1013 264 L 1001 259 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <path d="M 839 259 L 835 260 L 832 262 L 830 262 L 826 265 L 823 266 L 815 274 L 809 285 L 807 294 L 807 302 L 809 311 L 811 314 L 811 316 L 815 322 L 823 330 L 832 335 L 838 337 L 849 338 L 859 336 L 862 334 L 866 333 L 872 329 L 878 323 L 882 317 L 886 305 L 886 291 L 884 284 L 880 276 L 877 272 L 869 265 L 861 261 L 855 259 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <!-- 左摇杆区域 -->
                            <path d="M 373 213 L 365 214 L 353 217 L 337 224 L 335 226 L 332 227 L 325 232 L 313 244 L 304 257 L 297 274 L 294 288 L 294 309 L 297 323 L 303 338 L 305 340 L 306 343 L 313 353 L 324 364 L 332 370 L 335 371 L 337 373 L 347 378 L 356 381 L 372 384 L 385 384 L 402 381 L 411 378 L 423 372 L 432 366 L 440 359 L 446 352 L 453 342 L 458 332 L 458 330 L 461 324 L 464 310 L 464 287 L 460 270 L 458 267 L 458 265 L 453 255 L 446 245 L 433 232 L 423 225 L 411 219 L 402 216 L 386 213 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <path d="M 372 248 L 361 251 L 348 258 L 339 267 L 336 271 L 331 281 L 329 289 L 328 297 L 329 308 L 332 318 L 336 326 L 339 330 L 351 341 L 354 342 L 358 345 L 360 345 L 363 347 L 371 349 L 386 349 L 395 347 L 398 345 L 400 345 L 404 343 L 415 335 L 420 329 L 424 323 L 428 313 L 430 303 L 430 294 L 428 284 L 424 274 L 420 268 L 410 258 L 404 254 L 392 249 L 387 248 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <!-- 右侧额外按键 -->
                            <path d="M 913 186 L 901 190 L 899 192 L 896 193 L 888 201 L 881 215 L 880 221 L 880 229 L 881 235 L 885 245 L 887 248 L 896 257 L 907 263 L 917 265 L 922 265 L 932 263 L 935 261 L 939 260 L 945 256 L 951 250 L 954 244 L 956 242 L 959 232 L 959 218 L 957 211 L 953 203 L 949 198 L 943 193 L 934 188 L 928 186 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <!-- 顶部装饰线 -->
                            <path d="M 260 188 L 272 176 L 282 169 L 312 154 L 314 154 L 317 152 L 319 152 L 322 150 L 324 150 L 332 146 L 340 144 L 343 142 L 371 133 L 398 126 L 422 122 L 439 122 L 448 124 L 463 130 L 474 132 L 528 133 L 751 133 L 804 132 L 819 129 L 822 127 L 834 123 L 840 122 L 857 122 L 876 125 L 911 134 L 930 140 L 933 142 L 935 142 L 944 145 L 947 147 L 952 148 L 955 150 L 957 150 L 960 152 L 962 152 L 965 154 L 967 154 L 997 169 L 1006 175 L 1019 188" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <!-- Xbox Logo中心 -->
                            <path d="M 633 143 L 628 144 L 622 147 L 618 148 L 612 152 L 605 159 L 601 165 L 597 175 L 596 180 L 596 192 L 599 203 L 604 212 L 614 222 L 617 223 L 619 225 L 623 227 L 634 230 L 644 230 L 656 227 L 665 222 L 672 216 L 677 209 L 681 201 L 683 193 L 683 180 L 682 175 L 678 165 L 674 159 L 664 150 L 657 146 L 647 143 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                            <path d="M 617 154 L 619 153 L 627 154 L 633 156 L 639 160 L 646 156 L 656 153 L 660 153 L 664 156 L 662 158 L 655 161 L 649 165 L 649 167 L 659 178 L 663 184 L 668 194 L 671 204 L 668 209 L 667 204 L 660 193 L 644 176 L 639 173 L 636 175 L 623 188 L 613 202 L 612 206 L 609 210 L 608 204 L 611 194 L 616 184 L 620 178 L 630 168 L 630 165 L 624 161 L 617 158 L 615 156 Z" fill="none" stroke="#5eb9d0" stroke-width="1.5"/>
                        </svg>
                    </div>
                    
                    <!-- 控件层 -->
                    <div class="gamepad-controls">
                        <!-- 扳机 LT/RT -->
                        <div class="trigger-btn left-trigger" id="trigger-zl">
                            <div class="trigger-fill" id="trigger-zl-fill"></div>
                            <span class="trigger-label">LT</span>
                        </div>
                        <div class="trigger-btn right-trigger" id="trigger-zr">
                            <div class="trigger-fill" id="trigger-zr-fill"></div>
                            <span class="trigger-label">RT</span>
                        </div>
                        
                        <!-- 肩键 LB/RB -->
                        <div class="shoulder-btn left-shoulder" id="btn-l">LB</div>
                        <div class="shoulder-btn right-shoulder" id="btn-r">RB</div>
                        
                        <!-- 左摇杆 -->
                        <div class="stick-area left-stick">
                            <div class="stick-thumb" id="left-stick-thumb"></div>
                        </div>
                        
                        <!-- 右摇杆 -->
                        <div class="stick-area right-stick">
                            <div class="stick-thumb" id="right-stick-thumb"></div>
                        </div>
                        
                        <!-- 十字键 -->
                        <div class="dpad">
                            <div class="dpad-btn dpad-up" id="dpad-up">▲</div>
                            <div class="dpad-btn dpad-down" id="dpad-down">▼</div>
                            <div class="dpad-btn dpad-left" id="dpad-left">◀</div>
                            <div class="dpad-btn dpad-right" id="dpad-right">▶</div>
                            <div class="dpad-center"></div>
                        </div>
                        
                        <!-- ABXY -->
                        <div class="face-buttons">
                            <div class="face-btn btn-a" id="btn-a">A</div>
                            <div class="face-btn btn-b" id="btn-b">B</div>
                            <div class="face-btn btn-x" id="btn-x">X</div>
                            <div class="face-btn btn-y" id="btn-y">Y</div>
                        </div>
                        
                        <!-- 中间按键 - Xbox风格 -->
                        <div class="center-buttons">
                            <div class="center-btn" id="btn-minus">VIEW</div>
                            <div class="center-btn home-btn" id="btn-home">X</div>
                            <div class="center-btn" id="btn-plus">MENU</div>
                        </div>
                    </div>
                </div>
            </div>
            
            <!-- 3D姿态可视化面板 -->
            <div class="panel">
                <h2>🎲 3D姿态可视化</h2>
                <div id="imu-3d-panel" style="display:flex;justify-content:center;align-items:center;min-height:200px;">
                    <div style="text-align:center;opacity:0.5;">等待IMU数据...</div>
                </div>
            </div>
            
            <!-- IMU数据面板 -->
            <div class="panel">
                <h2>📐 IMU 姿态数据</h2>
                <div id="imu-data-panel">
                    <div style="text-align:center;opacity:0.5;padding:20px;">
                        IMU 不可用<br>切换到 Switch 模式可启用
                    </div>
                </div>
            </div>
            
            <!-- 震动控制 -->
            <div class="panel">
                <h2>📳 震动控制</h2>
                <div id="rumble-container">
                    <div style="display:flex;gap:15px;align-items:center;margin-bottom:15px;">
                        <label style="color:#aaa;font-size:0.85em;">强度:</label>
                        <input type="range" id="rumble-intensity" min="0" max="100" value="70" 
                               style="flex:1;accent-color:#0ff;">
                        <span id="rumble-intensity-value" style="width:40px;text-align:right;color:#0ff;">70%</span>
                    </div>
                    <div style="display:flex;gap:10px;flex-wrap:wrap;">
                        <button class="rumble-btn" onclick="sendRumble(0.3, 0.15)">轻</button>
                        <button class="rumble-btn" onclick="sendRumble(0.6, 0.2)">中</button>
                        <button class="rumble-btn" onclick="sendRumble(1.0, 0.3)">强</button>
                        <button class="rumble-btn" onclick="sendRumblePulse(5)">脉冲x5</button>
                        <button class="rumble-btn" onclick="sendRumbleStop()" style="background:linear-gradient(145deg,#a22,#811);">停止</button>
                    </div>
                    <div id="rumble-status" style="margin-top:10px;font-size:0.8em;color:#666;"></div>
                </div>
                <style>
                    .rumble-btn {
                        padding: 10px 20px;
                        background: linear-gradient(145deg, #2a5a8a, #1a3a5a);
                        border: 1px solid rgba(0,255,255,0.3);
                        border-radius: 8px;
                        color: #fff;
                        cursor: pointer;
                        font-size: 0.9em;
                        transition: all 0.1s;
                    }
                    .rumble-btn:hover {
                        background: linear-gradient(145deg, #3a7aaa, #2a5a7a);
                        box-shadow: 0 0 15px rgba(0,255,255,0.3);
                    }
                    .rumble-btn:active {
                        transform: scale(0.95);
                    }
                </style>
            </div>
            
            <!-- 原始数据 -->
            <div class="panel">
                <h2>📊 原始数据</h2>
                <div class="raw-data" id="raw-data">--</div>
            </div>
        </div>
    </div>
    
    <script>
        let frameCount = 0;
        let lastFpsTime = Date.now();
        
        // 按键ID映射
        const buttonMap = {
            'A': 'btn-a', 'B': 'btn-b', 'X': 'btn-x', 'Y': 'btn-y',
            'L': 'btn-l', 'R': 'btn-r', 'LB': 'btn-l', 'RB': 'btn-r',
            'ZL': 'trigger-zl', 'ZR': 'trigger-zr',
            'UP': 'dpad-up', 'DOWN': 'dpad-down', 'LEFT': 'dpad-left', 'RIGHT': 'dpad-right',
            'PLUS': 'btn-plus', 'MINUS': 'btn-minus', 'START': 'btn-plus', 'BACK': 'btn-minus',
            'HOME': 'btn-home', 'GUIDE': 'btn-home',
            'LS': 'left-stick-thumb', 'RS': 'right-stick-thumb'
        };
        
        function updateUI(state) {
            // 连接状态
            const connStatus = document.getElementById('connection-status');
            if (state.connected) {
                connStatus.textContent = '✅ 已连接';
                connStatus.className = 'status-item connected';
            } else {
                connStatus.textContent = '❌ 未连接';
                connStatus.className = 'status-item disconnected';
            }
            
            // 模式
            const modeNames = { 'switch': 'Switch Pro', 'xbox360': 'Xbox 360', 'android': 'Android' };
            document.getElementById('mode-status').textContent = '模式: ' + (modeNames[state.mode] || state.mode);
            
            // 电池
            const battery = state.battery || {};
            const batteryEl = document.getElementById('battery-status');
            if (battery.percent !== undefined) {
                let icon = '🔋';
                if (battery.charging) icon = '⚡';
                else if (battery.percent <= 20) icon = '🪫';
                batteryEl.textContent = icon + ' ' + battery.percent + '%';
                batteryEl.title = battery.status || '';
                if (battery.percent <= 20) {
                    batteryEl.style.color = '#f55';
                } else if (battery.percent <= 50) {
                    batteryEl.style.color = '#fa0';
                } else {
                    batteryEl.style.color = '#0f0';
                }
            }
            
            // 按键
            const buttons = state.buttons || {};
            // 先重置所有按键
            document.querySelectorAll('.pressed').forEach(el => el.classList.remove('pressed'));
            // 设置按下的按键
            for (const [name, pressed] of Object.entries(buttons)) {
                if (pressed) {
                    const id = buttonMap[name];
                    if (id) {
                        const el = document.getElementById(id);
                        if (el) el.classList.add('pressed');
                    }
                }
            }
            
            // 摇杆
            const sticks = state.sticks || {left: {x:0,y:0}, right: {x:0,y:0}};
            updateStick('left-stick-thumb', sticks.left);
            updateStick('right-stick-thumb', sticks.right);
            
            // 扳机
            const triggers = state.triggers || {left: 0, right: 0};
            document.getElementById('trigger-zl-fill').style.height = (triggers.left * 100) + '%';
            document.getElementById('trigger-zr-fill').style.height = (triggers.right * 100) + '%';
            
            // IMU
            updateIMU(state.imu);
            
            // 原始数据
            document.getElementById('raw-data').textContent = state.raw_hex || '--';
            
            // FPS
            frameCount++;
            const now = Date.now();
            if (now - lastFpsTime >= 1000) {
                document.getElementById('fps-status').textContent = 'FPS: ' + frameCount;
                frameCount = 0;
                lastFpsTime = now;
            }
        }
        
        function updateStick(id, pos) {
            const thumb = document.getElementById(id);
            if (!thumb) return;
            
            const x = Math.max(-1, Math.min(1, pos.x || 0));
            const y = Math.max(-1, Math.min(1, pos.y || 0));
            
            // 移动范围为父元素的25%
            const offsetX = x * 25;
            const offsetY = -y * 25;
            
            thumb.style.transform = `translate(calc(-50% + ${offsetX}px), calc(-50% + ${offsetY}px))`;
        }
        
        let imuInitialized = false;
        
        function initIMUPanels() {
            if (imuInitialized) return;
            
            const panel3d = document.getElementById('imu-3d-panel');
            const panelData = document.getElementById('imu-data-panel');
            
            // 3D正方体面板 - 只创建一次
            panel3d.innerHTML = 
                '<div class="cube-container">' +
                    '<div class="cube" id="imu-cube">' +
                        '<div class="cube-face cube-front">F</div>' +
                        '<div class="cube-face cube-back">B</div>' +
                        '<div class="cube-face cube-top">T</div>' +
                        '<div class="cube-face cube-bottom">D</div>' +
                        '<div class="cube-face cube-left">L</div>' +
                        '<div class="cube-face cube-right">R</div>' +
                    '</div>' +
                '</div>';
            
            // 数据面板 - 只创建一次，使用span占位符
            panelData.innerHTML = 
                '<div style="display:flex;gap:15px;flex-wrap:wrap;align-items:flex-start;">' +
                    '<div style="flex:1;min-width:180px;">' +
                        '<div class="imu-data-section">' +
                            '<h4>姿态角 (融合)</h4>' +
                            '<div id="imu-bar-pitch"></div>' +
                            '<div id="imu-bar-roll"></div>' +
                            '<div id="imu-bar-yaw"></div>' +
                        '</div>' +
                        '<div style="margin-top:15px;text-align:center;">' +
                            '<div id="imu-angles-text" style="color:#888;font-size:0.85em;margin-bottom:8px;">P: 0° R: 0° Y: 0°</div>' +
                            '<button id="reset-imu-btn" style="padding:10px 25px;background:linear-gradient(145deg,#2a5a8a,#1a3a5a);border:1px solid rgba(0,255,255,0.3);border-radius:8px;color:#fff;cursor:pointer;font-size:0.9em;">重置姿态</button>' +
                        '</div>' +
                    '</div>' +
                    '<div style="flex:1;min-width:180px;">' +
                        '<div class="imu-data-section">' +
                            '<h4>加速度 (g)</h4>' +
                            '<div id="imu-bar-ax"></div>' +
                            '<div id="imu-bar-ay"></div>' +
                            '<div id="imu-bar-az"></div>' +
                        '</div>' +
                        '<div class="imu-data-section" style="margin-top:10px;">' +
                            '<h4>陀螺仪 (°/s)</h4>' +
                            '<div id="imu-bar-gx"></div>' +
                            '<div id="imu-bar-gy"></div>' +
                            '<div id="imu-bar-gz"></div>' +
                        '</div>' +
                    '</div>' +
                '</div>';
            
            // 绑定重置按钮事件 - 只绑定一次
            document.getElementById('reset-imu-btn').onclick = resetIMU;
            
            imuInitialized = true;
        }
        
        function updateIMU(imu) {
            const panel3d = document.getElementById('imu-3d-panel');
            const panelData = document.getElementById('imu-data-panel');
            
            if (!imu || !imu.available) {
                if (imuInitialized) {
                    imuInitialized = false;
                }
                panel3d.innerHTML = '<div style="text-align:center;opacity:0.5;">等待IMU数据...</div>';
                panelData.innerHTML = '<div style="text-align:center;opacity:0.5;padding:20px;">IMU 不可用<br>切换到 Switch 模式可启用</div>';
                return;
            }
            
            // 初始化面板结构（只执行一次）
            initIMUPanels();
            
            const yaw = imu.yaw || 0;
            
            // 只更新数值，不重建DOM
            document.getElementById('imu-bar-pitch').innerHTML = createIMUBar('Pitch', imu.pitch, 90);
            document.getElementById('imu-bar-roll').innerHTML = createIMUBar('Roll', imu.roll, 180);
            document.getElementById('imu-bar-yaw').innerHTML = createIMUBar('Yaw', yaw, 180);
            
            document.getElementById('imu-bar-ax').innerHTML = createIMUBar('X', imu.accel.x, 2);
            document.getElementById('imu-bar-ay').innerHTML = createIMUBar('Y', imu.accel.y, 2);
            document.getElementById('imu-bar-az').innerHTML = createIMUBar('Z', imu.accel.z, 2);
            
            document.getElementById('imu-bar-gx').innerHTML = createIMUBar('X', imu.gyro.x, 500);
            document.getElementById('imu-bar-gy').innerHTML = createIMUBar('Y', imu.gyro.y, 500);
            document.getElementById('imu-bar-gz').innerHTML = createIMUBar('Z', imu.gyro.z, 500);
            
            document.getElementById('imu-angles-text').textContent = 
                'P: ' + imu.pitch.toFixed(1) + '° R: ' + imu.roll.toFixed(1) + '° Y: ' + yaw.toFixed(1) + '°';
            
            // 更新3D正方体
            const cube = document.getElementById('imu-cube');
            if (cube) {
                cube.style.transform = 'rotateX(' + (-imu.pitch) + 'deg) rotateY(' + imu.roll + 'deg) rotateZ(' + (-yaw) + 'deg)';
            }
        }
        
        async function resetIMU() {
            const status = document.getElementById('rumble-status');
            try {
                const resp = await fetch('/api/imu/reset');
                const result = await resp.json();
                if (status) {
                    status.textContent = result.message || 'IMU姿态已重置';
                    status.style.color = '#0f0';
                }
            } catch (e) {
                if (status) {
                    status.textContent = '重置失败: ' + e.message;
                    status.style.color = '#f55';
                }
            }
        }
        
        function createIMUBar(label, value, maxVal) {
            const percent = Math.min(100, Math.abs(value) / maxVal * 100);
            const isPositive = value >= 0;
            const displayVal = maxVal >= 100 ? value.toFixed(0) : value.toFixed(3);
            
            return `
                <div class="imu-bar-container">
                    <span class="imu-bar-label">${label}</span>
                    <div class="imu-bar">
                        <div class="imu-bar-center"></div>
                        <div class="imu-bar-fill ${isPositive ? 'positive' : 'negative'}" 
                             style="width: ${percent/2}%"></div>
                    </div>
                    <span class="imu-bar-value">${displayVal}</span>
                </div>
            `;
        }
        
        async function fetchState() {
            try {
                const response = await fetch('/api/state');
                const state = await response.json();
                updateUI(state);
            } catch (e) {
                updateUI({ connected: false, mode: 'error' });
            }
            setTimeout(fetchState, 33);
        }
        
        // 震动控制
        document.getElementById('rumble-intensity').addEventListener('input', function() {
            document.getElementById('rumble-intensity-value').textContent = this.value + '%';
        });
        
        async function sendRumble(intensityMult, duration) {
            const baseIntensity = document.getElementById('rumble-intensity').value / 100;
            const intensity = baseIntensity * intensityMult;
            const status = document.getElementById('rumble-status');
            
            try {
                const response = await fetch(`/api/rumble?intensity=${intensity}&duration=${duration}`);
                const result = await response.json();
                status.textContent = result.message;
                status.style.color = result.success ? '#0f0' : '#f55';
            } catch (e) {
                status.textContent = '发送失败';
                status.style.color = '#f55';
            }
        }
        
        async function sendRumblePulse(count) {
            const intensity = document.getElementById('rumble-intensity').value / 100;
            const status = document.getElementById('rumble-status');
            
            try {
                const response = await fetch(`/api/rumble?intensity=${intensity}&pulse=${count}`);
                const result = await response.json();
                status.textContent = result.message;
                status.style.color = result.success ? '#0f0' : '#f55';
            } catch (e) {
                status.textContent = '发送失败';
                status.style.color = '#f55';
            }
        }
        
        async function sendRumbleStop() {
            const status = document.getElementById('rumble-status');
            try {
                const response = await fetch('/api/rumble?intensity=0');
                const result = await response.json();
                status.textContent = '已停止';
                status.style.color = '#888';
            } catch (e) {
                status.textContent = '发送失败';
                status.style.color = '#f55';
            }
        }
        
        fetchState();
    </script>
</body>
</html>
'''


# 全局震动队列
rumble_queue = []
rumble_lock = threading.Lock()

class RequestHandler(SimpleHTTPRequestHandler):
    """HTTP请求处理器"""
    
    def log_message(self, format, *args):
        """静默常规请求日志"""
        pass
    
    def log_error(self, format, *args):
        """只记录非连接断开的错误"""
        if 'Broken pipe' not in str(args) and 'Connection reset' not in str(args):
            SimpleHTTPRequestHandler.log_error(self, format, *args)
    
    def do_GET(self):
        try:
            if self.path == '/':
                self.send_response(200)
                self.send_header('Content-type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(HTML_PAGE.encode('utf-8'))
            elif self.path == '/api/state':
                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                with state_lock:
                    self.wfile.write(json.dumps(gamepad_state).encode('utf-8'))
            elif self.path.startswith('/api/rumble'):
                self.handle_rumble()
            elif self.path == '/api/imu/reset':
                self.handle_imu_reset()
            else:
                self.send_error(404)
        except BrokenPipeError:
            pass  # 客户端断开连接，静默忽略
        except ConnectionResetError:
            pass  # 连接被重置，静默忽略
    
    def handle_rumble(self):
        """处理震动请求"""
        
        query = parse_qs(urlparse(self.path).query)
        
        intensity = float(query.get('intensity', [0.5])[0])
        duration = float(query.get('duration', [0.2])[0])
        pulse = int(query.get('pulse', [0])[0])
        
        result = {'success': False, 'message': ''}
        
        with rumble_lock:
            if pulse > 0:
                # 脉冲模式
                rumble_queue.append(('pulse', intensity, pulse))
                result = {'success': True, 'message': f'脉冲震动 x{pulse}'}
            elif intensity > 0:
                rumble_queue.append(('rumble', intensity, duration))
                result = {'success': True, 'message': f'震动 {int(intensity*100)}% / {duration}s'}
            else:
                rumble_queue.append(('stop', 0, 0))
                result = {'success': True, 'message': '停止震动'}
        
        self.send_response(200)
        self.send_header('Content-type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(json.dumps(result).encode('utf-8'))
    
    def handle_imu_reset(self):
        """处理IMU重置请求"""
        global gamepad_reader
        if gamepad_reader:
            gamepad_reader.reset_imu()
        
        self.send_response(200)
        self.send_header('Content-type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(json.dumps({'success': True, 'message': 'IMU已重置'}).encode('utf-8'))
    
    def log_message(self, format, *args):
        pass  # 禁用日志


# 全局变量用于IMU重置
gamepad_reader = None


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """多线程HTTP服务器"""
    allow_reuse_address = True


def gamepad_thread(reader):
    """手柄读取线程"""
    while reader.running:
        if not reader.device:
            if not reader.find_and_connect():
                time.sleep(1)
                continue
        
        # 处理震动队列
        with rumble_lock:
            if rumble_queue:
                cmd = rumble_queue.pop(0)
                action, intensity, param = cmd
                
                if action == 'rumble':
                    reader.send_rumble(intensity)
                    # 在后台线程中延时停止
                    def stop_after(delay):
                        time.sleep(delay)
                        reader.send_rumble(0)
                    threading.Thread(target=stop_after, args=(param,), daemon=True).start()
                    
                elif action == 'pulse':
                    # 脉冲震动
                    def do_pulse(count, intensity):
                        for _ in range(count):
                            reader.send_rumble(intensity)
                            time.sleep(0.12)
                            reader.send_rumble(0)
                            time.sleep(0.08)
                    threading.Thread(target=do_pulse, args=(param, intensity), daemon=True).start()
                    
                elif action == 'stop':
                    reader.send_rumble(0)
        
        if not reader.read_once():
            reader.device = None
            time.sleep(0.5)


def kill_port_occupier(port):
    """杀死占用指定端口的进程"""
    import subprocess
    import signal
    import os
    
    try:
        # 方法1: 使用fuser
        result = subprocess.run(
            ['fuser', '-k', f'{port}/tcp'],
            capture_output=True, timeout=5
        )
        if result.returncode == 0:
            print(f"已结束占用端口 {port} 的进程")
            time.sleep(1)
            return True
    except Exception:
        pass
    
    try:
        # 方法2: 使用lsof
        result = subprocess.run(
            ['lsof', '-ti', f':{port}'],
            capture_output=True, text=True, timeout=5
        )
        pids = result.stdout.strip().split('\n')
        for pid in pids:
            if pid:
                try:
                    os.kill(int(pid), signal.SIGKILL)
                    print(f"已杀死进程 {pid}")
                except Exception:
                    pass
        time.sleep(1)
        return True
    except Exception:
        pass
    
    return False


def main():
    # 获取本机IP
    def get_ip():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('8.8.8.8', 80))
            ip = s.getsockname()[0]
        except:
            ip = '127.0.0.1'
        finally:
            s.close()
        return ip
    
    host = '0.0.0.0'
    port = 8080
    local_ip = get_ip()
    
    print("╔══════════════════════════════════════════════════════════╗")
    print("║           shanwan手柄 Web 监控服务器                        ║")
    print("╚══════════════════════════════════════════════════════════╝")
    print()
    print(f"  本机访问: http://localhost:{port}")
    print(f"  局域网访问: http://{local_ip}:{port}")
    print()
    print("  按 Ctrl+C 停止服务器")
    print()
    
    # 检查端口占用
    try:
        test_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        test_sock.settimeout(1)
        result = test_sock.connect_ex(('127.0.0.1', port))
        test_sock.close()
        
        if result == 0:
            print(f"端口 {port} 被占用，正在释放...")
            kill_port_occupier(port)
    except Exception:
        pass
    
    # 启动手柄读取线程
    global gamepad_reader
    reader = GamepadReader()
    gamepad_reader = reader
    reader.running = True
    gp_thread = threading.Thread(target=gamepad_thread, args=(reader,), daemon=True)
    gp_thread.start()
    
    # 启动Web服务器
    try:
        server = ThreadedHTTPServer((host, port), RequestHandler)
    except OSError as e:
        print(f"无法绑定端口 {port}: {e}")
        print("尝试强制释放端口...")
        kill_port_occupier(port)
        time.sleep(2)
        server = ThreadedHTTPServer((host, port), RequestHandler)
    
    try:
        print("服务器已启动，等待连接...")
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止服务器...")
        reader.running = False
        server.shutdown()
        print("已停止")


if __name__ == "__main__":
    main()
