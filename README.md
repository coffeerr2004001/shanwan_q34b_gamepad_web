# 🎮 ShanWan Q34B 游戏手柄 Web 控制监控工具

* 基于 Python 的 USB 游戏手柄[ShanWan Q34B]实时监控与控制工具
* 通过 Web 界面展示手柄状态、IMU 姿态数据，并支持震动控制。
* 用于: 使用游戏手柄来操作机床, 机器人等.
* 主要程序及文档由AI生成.
* ShanWan Q34B 售价 < 40RMB.

## 功能特性

- **实时按键监控** - 显示所有按键状态（ABXY、方向键、肩键、扳机等）
- **双摇杆可视化** - 实时显示左右摇杆位置
- **6轴IMU数据** - 加速度计 + 陀螺仪数据，支持姿态融合
- **3D姿态可视化** - 实时3D正方体显示设备姿态（Pitch/Roll/Yaw）
- **震动控制** - 支持网页控制手柄震动（强度可调）
- **电池电量** - 实时显示电池电量百分比
- **Xbox风格界面** - 精美的SVG手柄轮廓图

## 硬件支持

| 设备         | 型号     | VID:PID   | 模式       |
| ------------ | -------- | --------- | ---------- |
| Shanwan Q34B | 多模手柄 | 057E:2009 | Switch Pro |

> Q34B 手柄需切换到 **接收器 + Switch 模式 **才能启用 IMU 和震动功能

## 系统要求

- Linux (测试于 Debian/Ubuntu)
- Python 3.8+
- USB 连接

## 快速开始

### 1. 安装依赖

```bash
pip install pyusb
```

### 2. 配置 USB 权限

创建 udev 规则（免 sudo 运行）：

```bash
sudo tee /etc/udev/rules.d/99-gamepad.rules << 'EOF'
# Switch Pro Controller
SUBSYSTEM=="usb", ATTR{idVendor}=="057e", ATTR{idProduct}=="2009", MODE="0666"
EOF

sudo udevadm control --reload-rules
sudo udevadm trigger
```

### 3. 运行

```bash
python3 gamepad_web_server.py
```

### 4. 访问

打开浏览器访问：**http://localhost:8080**

或从局域网其他设备访问：**http://<服务器IP>:8080**

## 界面说明

### 手柄状态

![手柄状态](screenshots/image1.png)

- SVG 轮廓图展示 Xbox 风格手柄外形
- 按键按下时高亮显示（绿色）
- 双摇杆位置实时跟踪
- LT/RT 扳机按压程度可视化
- 电池电量实时显示

### IMU 姿态

![IMU数据](screenshots/image2.png)

| 数据   | 说明                       |
| ------ | -------------------------- |
| Pitch  | 俯仰角（前后倾斜）         |
| Roll   | 横滚角（左右倾斜）         |
| Yaw    | 偏航角（水平旋转，相对值） |
| 加速度 | 3轴加速度 (g)              |
| 陀螺仪 | 3轴角速度 (°/s)           |

**重置姿态**：点击按钮将当前位置设为零点参考

### 震动控制

- 调节强度滑块 (0-100%)
- 预设按钮：轻、中、强
- 脉冲模式：连续震动5次
- 停止按钮：立即停止震动

## API 接口

| 端点                                       | 方法 | 说明              |
| ------------------------------------------ | ---- | ----------------- |
| `/`                                      | GET  | Web 界面          |
| `/api/state`                             | GET  | 获取手柄状态 JSON |
| `/api/rumble?intensity=0.5&duration=0.2` | GET  | 触发震动          |
| `/api/imu/reset`                         | GET  | 重置 IMU 姿态     |

### 状态数据示例

```json
{
  "connected": true,
  "mode": "switch",
  "buttons": {
    "A": false, "B": false, "X": false, "Y": false,
    "UP": false, "DOWN": false, "LEFT": false, "RIGHT": false,
    "L": false, "R": false, "ZL": false, "ZR": false
  },
  "sticks": {
    "left": {"x": 0.0, "y": 0.0},
    "right": {"x": 0.0, "y": 0.0}
  },
  "imu": {
    "available": true,
    "pitch": 0.0, "roll": 0.0, "yaw": 0.0,
    "accel": {"x": 0.0, "y": 0.0, "z": 1.0},
    "gyro": {"x": 0.0, "y": 0.0, "z": 0.0}
  },
  "battery": {
    "level": 6,
    "percent": 75,
    "charging": false,
    "status": "电量高"
  }
}
```

## 技术细节

### IMU 数据处理

- **互补滤波**：融合加速度计和陀螺仪数据，权重 α=0.98
- **自动校准**：启动时收集100个陀螺仪样本计算零偏
- **姿态重置**：支持运行时重新校准零点

### 按键映射

Switch Pro Controller 原始按键与显示映射：

| 原始 | 显示 | 说明      |
| ---- | ---- | --------- |
| Y    | X    | Xbox 布局 |
| X    | Y    | Xbox 布局 |
| B    | A    | Xbox 布局 |
| A    | B    | Xbox 布局 |

## 文件结构

```
joystick/
├── gamepad_web_server.py   # 主程序
├── xbox_controller.html    # SVG 资源
├── screenshots/            # 截图
└── README.md               # 本文档
```

## 故障排除

### 设备未找到

```bash
# 检查 USB 连接
lsusb | grep -i nintendo

# 检查权限
ls -la /dev/bus/usb/*/
```

### 端口被占用

程序会自动尝试终止占用端口的进程，如仍失败：

```bash
# 手动终止
fuser -k 8080/tcp
```

### IMU 数据异常

1. 确保手柄处于 Switch 模式
2. 点击"重置姿态"按钮重新校准
3. 保持手柄静止几秒让陀螺仪校准完成

### 手柄型号: shanwan Q34B

![Q34B手柄](screenshots/image.png)
