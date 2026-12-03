<p align="center">
  <a href="../../releases/latest"><img alt="download" src="https://img.shields.io/github/v/release/846961548/xiaomi-ocr-do-it?style=for-the-badge&color=2ea44f"></a>
  <a href="../../releases/latest"><img alt="size" src="https://img.shields.io/badge/zip-507%20MB-blue?style=for-the-badge"></a>
  <img alt="platform" src="https://img.shields.io/badge/Windows-10%20%2F%2011%20x64-0078D4?style=for-the-badge">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green?style=for-the-badge">
</p>

<h1 align="center">小米 OCR 本地客户端（便携版）</h1>

<p align="center">票据 / 表格识别，<b>全程只在本机推理</b>，不经过任何云服务。</p>

<p align="center"><b><a href="../../releases/latest">⬇ 直接下载（507 MB，免安装）</a></b><br>
解压 → 双击 <code>启动.bat</code> → 浏览器自动打开</p>

<p align="center"><b>中文</b> · <a href="README.en.md">English</a></p>

---

一个**只在本机运行**的票据/表格识别客户端。图片交给本机的 Ollama 模型识别，不经过任何网站、云服务或第三方 API；所有请求都只发往 `127.0.0.1`，页面不引用任何外部字体或 CDN。

Windows 便携包，解压双击即用，不需要装 Python。

## 下载

到 [Releases](../../releases) 下载 `xiaomi-ocr-portable.zip`（约 507 MB）。

解压后约 1.15 GB，第一次运行会提示下载识别模型（约 1.8 GB，只下一次），之后完全离线。

## 它解决什么问题

单据、发票、报销单这类图片，人工录成表格又慢又容易错。这个工具：

- 一次拖进几十张图，自动排队识别；
- 每张票抽成一行，可识别日期、金额、编号、姓名、单位/机构、天数等常见字段；
- **两道金额校验**：分项与总额、支付构成与合计，对不上的行自动标黄提示；
- 导出 Excel（明细 / 按人汇总 / 说明三张表），也可以用自己的表头列顺序导出；
- **随时停止**：识别到一半点「停止识别」，当前这张跑完就停，已识别的行照样能导出；
- **附带区域图**：勾选后导出会多出一个 zip，里面是每张单据裁好的表格区域图（`crops/<文件名>_区域.jpg`），方便留档或传阅；
- 表格里点任意一行，右侧立刻放大显示对应的那张票，并框出字段所在的**具体单元格**，方便逐个核对；
- 通用表格模式：任意报表截图/PDF，每张一个工作表，另附一张「合并」表把多页拼成一张（自动去掉重复表头、带来源文件名）。

## 快速开始

1. 解压到任意目录（中文路径也可以）；
2. 双击 `启动.bat`；
3. 第一次提示下载模型，输 `Y` 等它下完；
4. 浏览器会自动打开 `http://127.0.0.1:8791/`，把图片拖进左侧即可。

关闭任务栏里最小化的「小米OCR服务」窗口即可停止服务。

## 速度

| 环境 | 单张票据 |
|---|---|
| NVIDIA 显卡（官方 Ollama） | 12–18 秒 |
| 纯 CPU（包内自带 Ollama） | 30–40 秒 |

包里自带了一个 CPU 版的 Ollama，所以什么都不装也能跑。如果装了[官方 Ollama](https://ollama.com/download/windows)，程序会**自动优先用官方的**，有 N 卡就走显卡。两者共用同一个模型目录，装完不重复下载。

## 目录结构

```
小米OCR便携版\
  启动.bat                 双击这个
  launch.ps1               启动逻辑：找 Ollama → 拉模型 → 起服务 → 开窗口
  python\                  自带的 Python 3.13 运行时 + 依赖
  ollama\                  自带的 CPU 版 Ollama（找不到官方版时才用）
  pipeline\                识别管线 + 版面模型 PP-DocLayoutV3（Apache-2.0）
  app\                     网页程序与识别结果（runtime 子目录）
  使用说明.txt
```

## 工作原理

```
图片 ──► app\server.py（本地 HTTP 服务，127.0.0.1:8791）
           └─► pipeline\skills\xiaomi-ocr\mcp_ocr_server.py
                 ├─ PP-DocLayoutV3（Paddle）做版面分析，切出表格/文字区域
                 ├─ 每块区域送本机 Ollama 的 xiaomi-ocr-0（0.8B）识别成 HTML
                 └─ 拼回 markdown → server.py 解析表格 → 字段对位 → 勾稽校验 → xlsx
```

字段定位用两套坐标：一是 OCR 返回的归一化区域框（用于整图标注），二是在表格 HTML 里反推的横竖线网格（用于精确定位某个字段所在的格子）。

## 隐私

- 全部推理在本机；程序没有任何对外连接，页面无外部资源。
- 上传的图片和导出文件都在 `app\runtime\` 下，整目录删掉即可。
- 仓库和安装包里**不含任何人的票据数据，也不含模型权重**。

## 已知限制

- 仅 Windows 10/11 64 位。
- 票据模式靠「标签 + 值」结构抽字段，字段名来自单据自身；但抬头位置（编号/日期）是按常见版式估计的，换版式可能抽不到，需要手填或用通用表格模式。
- OCR 仍会出错（0.8B 小模型），所以才有勾稽校验和人工核对界面；导出前请把标黄的行核一遍。
- 模型 `longwayxu/xiaomi-ocr-0:bf16` 由第三方发布，许可归其作者，本仓库不打包、不再分发其权重。

## 从源码构建

```powershell
# 需要：Windows、Python 3.13、已装好依赖的 venv、Ollama
.\build\build-package.ps1 -Venv D:\小米OCR\py -Pipeline C:\path\to\Xiaomi-OCR-0 -Out D:\build
```

脚本会拼出 `python\`、`pipeline\`、`ollama\`（CPU 后端）、`app\`，最后打 zip。详见脚本内的注释。

## 许可

本仓库的代码（`src\`、`build\`）以 MIT 许可发布，见 [LICENSE](LICENSE)。
随包分发的第三方组件及其许可见 [THIRD_PARTY.md](THIRD_PARTY.md)。

## 免责

个人自用工具，与任何机构无关。识别结果仅供参考，请勿直接作为报销、审计或法律依据。
