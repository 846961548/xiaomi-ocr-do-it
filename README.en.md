<p align="center">
  <a href="../../releases/latest"><img alt="download" src="https://img.shields.io/github/v/release/846961548/xiaomi-ocr-do-it?style=for-the-badge&color=2ea44f"></a>
  <a href="../../releases/latest"><img alt="size" src="https://img.shields.io/badge/zip-507%20MB-blue?style=for-the-badge"></a>
  <img alt="platform" src="https://img.shields.io/badge/Windows-10%20%2F%2011%20x64-0078D4?style=for-the-badge">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-green?style=for-the-badge">
</p>

<h1 align="center">Xiaomi OCR Local Client (portable)</h1>

<p align="center">Receipt / table OCR that runs <b>entirely on your own machine</b> — no cloud service involved.</p>

<p align="center"><b><a href="../../releases/latest">⬇ Download (507 MB, no install)</a></b><br>
Unzip → double-click <code>启动.bat</code> → your browser opens automatically</p>

<p align="center"><a href="README.md">中文</a> · <b>English</b></p>

---

A receipt/table OCR client that runs **only on your machine**. Images are sent to a local Ollama model — no website, cloud service or third-party API is involved. Every request goes to `127.0.0.1`, and the web page references no external fonts or CDNs.

Portable Windows bundle: unzip and double-click, no Python installation needed.

## Download

Grab `xiaomi-ocr-portable.zip` (about 507 MB) from [Releases](../../releases).

It unpacks to about 1.15 GB. On first run it asks to download the OCR model (about 1.8 GB, once only); afterwards it is fully offline.

## What it solves

Turning photos of insurance settlement statements, invoices and expense forms into a spreadsheet by hand is slow and error-prone. This tool:

- queues dozens of images at once and processes them sequentially;
- turns each document into one row with fields: name, age, personnel category, visit type, hospital, inpatient days, admission / discharge / settlement dates, total cost, pooled-fund payment, large-amount payment, civil-servant subsidy, account payment, fund total, employer, ID number, voucher number;
- runs **three automatic consistency checks** — `fund total = pooled + civil-servant + large-amount + account` and `total cost = entered-pool + class-B self-pay + self-pay` — and highlights rows that do not add up;
- exports Excel (detail / per-person summary / notes), optionally in **your own column order**;
- click any row in the table and the matching document is magnified on the right, with the **exact cell** for that field outlined, so you can verify field by field;
- generic table mode: any report screenshot or PDF is turned into a previewable table.

## Quick start

1. Unzip anywhere (non-ASCII paths such as Chinese are fine);
2. double-click `启动.bat` ("Start");
3. on first run type `Y` to download the model and wait;
4. the browser opens `http://127.0.0.1:8791/` — drag your images into the left panel.

To stop the service, close the minimised "小米OCR服务" console window.

## Speed

| Environment | Per document |
|---|---|
| NVIDIA GPU (official Ollama) | 12–18 s |
| CPU only (bundled Ollama) | 30–40 s |

The bundle ships a CPU build of Ollama, so nothing has to be installed. If you install the [official Ollama](https://ollama.com/download/windows), the launcher **prefers it automatically** and uses the GPU when available. Both share the same model directory, so nothing is downloaded twice.

## Layout

```
小米OCR便携版\
  启动.bat                 double-click this
  launch.ps1               launcher: find Ollama → pull model → start service → open window
  python\                  bundled Python 3.13 runtime + dependencies
  ollama\                  bundled CPU Ollama (used only if no official install is found)
  pipeline\                OCR pipeline + PP-DocLayoutV3 layout model (Apache-2.0)
  app\                     web app and results (runtime subdirectory)
  使用说明.txt             usage notes (Chinese)
```

## How it works

```
image ──► app\server.py (local HTTP service on 127.0.0.1:8791)
            └─► pipeline\skills\xiaomi-ocr\mcp_ocr_server.py
                  ├─ PP-DocLayoutV3 (Paddle) for layout analysis: table / text regions
                  ├─ each region goes to the local Ollama model xiaomi-ocr-0 (0.8B) → HTML
                  └─ rebuilt into markdown → server.py parses the table → field mapping
                     → consistency checks → xlsx
```

Fields are located with two coordinate systems: the normalised region boxes returned by the OCR engine (for whole-image annotation) and a grid of horizontal/vertical lines recovered from the table HTML (to outline the exact cell a field lives in).

## Privacy

- All inference is local; the program makes no outbound connections and the page loads no external assets.
- Uploaded images and exported files live under `app\runtime\`; delete that folder to wipe them.
- This repository and the release bundle contain **no real receipt data and no model weights**.

## Known limitations

- Windows 10/11 x64 only.
- The voucher field rules are tuned for one layout family (Jilin Province medical-insurance payment vouchers). For other layouts use generic table mode, or edit `LABEL_ALIASES` in `src/server.py`.
- A 0.8B model still makes mistakes — that is why there are consistency checks and a manual review UI. Review the highlighted rows before exporting.
- The model `longwayxu/xiaomi-ocr-0:bf16` is published by a third party under its own licence; this repository neither bundles nor redistributes its weights.

## Build from source

```powershell
# Requires: Windows, Python 3.13, a venv with the dependencies, Ollama
.\build\build-package.ps1 -Venv D:\小米OCR\py -Pipeline C:\path\to\Xiaomi-OCR-0 -Out D:\build
```

The script assembles `python\`, `pipeline\`, `ollama\` (CPU backend) and `app\`, then zips them. See the comments inside the script.

## Licence

Code in this repository (`src\`, `build\`) is released under the MIT licence — see [LICENSE](LICENSE).
Third-party components shipped in the bundle and their licences are listed in [THIRD_PARTY.md](THIRD_PARTY.md).

## Disclaimer

A personal utility, not affiliated with any organisation. OCR results are for reference only — do not use them directly as a basis for reimbursement, audit or legal purposes.
