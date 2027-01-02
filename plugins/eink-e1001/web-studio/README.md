# E1001 浏览器免安装直刷工具（`plugins/eink-e1001/web-studio`）

零依赖单文件 HTML 工具（Chrome / Edge WebSerial），让 Seeed Studio reTerminal E1001 机主**无需安装 Python、无需配置 Wi-Fi**，插上 USB-C 线即可 2 秒推送四级灰阶画面。

## 使用方式

### 方式一：直接访问托管页面（推荐）
打开 GitHub Pages 静态页（或任意 HTTPS 托管地址）：
- `https://liao-tingfeng.github.io/agentbus/`

### 方式二：本机一行命令启动（离线可用）
> Chrome WebSerial 要求安全上下文（`https://` 或 `http://localhost`），请勿直接双击 `file://` 打开。

```bash
python3 -m http.server 8790 --directory plugins/eink-e1001/web-studio
# 浏览器打开 http://localhost:8790
```

## 功能概览
1. **内置示例**：3 套 100% 合成数据看板（工作日总览 / 深度专注 / 待办清空），一键体验真实四灰刷新效果。
2. **自定义待办**：直接输入标题、本人待办、近期日程与项目进展，左侧 800×480 四灰画布实时重绘并一键上屏。
3. **任意图片直刷**：拖入本地 PNG / JPG / WebP，支持裁切/留白缩放、对比度/亮度调节与 Floyd-Steinberg 四阶抖动，纯本地转换零上传。

## 串口协议兼容性
完全复用 `plugins/eink-e1001/firmware/e1001_usb_receiver.ino` 的 `E101` 协议（460800 波特率、4000 字节分片流控、IEEE CRC32 校验），与 `usb_sync.py` 及 `agentbus` 自动推图无缝兼容。
