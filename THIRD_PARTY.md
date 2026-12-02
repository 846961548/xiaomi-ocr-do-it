# 第三方组件与许可

本项目自身代码以 MIT 发布。可执行包（`小米OCR便携版.zip`）内还分发了下列第三方组件，
它们各自的许可证原文随组件一起保留在包内对应位置。

| 组件 | 版本 | 许可 | 包内位置 |
|---|---|---|---|
| Python | 3.13 | PSF License | `python\LICENSE.txt` |
| PaddlePaddle | 3.3.1 | Apache-2.0 | `python\Lib\site-packages\paddlepaddle-3.3.1.dist-info\LICENSE` |
| PaddleX（含 PP-DocLayoutV3 版面模型） | 3.7.2 | Apache-2.0 | `pipeline\LICENSE`、`pipeline\.paddlex-cache\official_models\PP-DocLayoutV3` |
| xiaomi-ocr 管线适配层 | — | Apache-2.0 | `pipeline\LICENSE` |
| Ollama | 0.40.x | MIT | `ollama\ollama.exe`（CPU 后端） |
| llama.cpp（libllama / ggml 等） | — | MIT | `ollama\lib\ollama\LLAMA_CPP_LICENSE` |
| NumPy | 2.3.x | BSD-3-Clause | `python\Lib\site-packages\numpy-*.dist-info\LICENSE.txt` |
| SciPy | 1.18.x | BSD-3-Clause | `python\Lib\site-packages\scipy-*.dist-info\LICENSE.txt` |
| pandas | 3.1.x | BSD-3-Clause | `python\Lib\site-packages\pandas-*.dist-info\licenses\LICENSE` |
| scikit-image | 0.26.x | BSD-3-Clause | `python\Lib\site-packages\scikit_image-*.dist-info\LICENSE.txt` |
| OpenCV | 5.0.x | Apache-2.0 | `python\Lib\site-packages\cv2\LICENSE.txt` |
| Pillow | 13.0 | MIT-CMU (HPND) | `python\Lib\site-packages\pillow-*.dist-info\licenses\LICENSE` |
| openpyxl | 3.1.5 | MIT | `python\Lib\site-packages\openpyxl-*.dist-info` |
| pypdfium2（含 PDFium） | 5.15 | Apache-2.0 / BSD-3-Clause | `python\Lib\site-packages\pypdfium2-*.dist-info\licenses\` |
| ModelScope | 1.40.x | Apache-2.0 | `python\Lib\site-packages\modelscope-*.dist-info\licenses\LICENSE` |
| requests | 2.34.x | Apache-2.0 | `python\Lib\site-packages\requests-*.dist-info\licenses\LICENSE` |
| PyYAML | 6.0.2 | MIT | `python\Lib\site-packages\PyYAML-*.dist-info\LICENSE` |
| tqdm | 4.70.x | MPL-2.0 / MIT | `python\Lib\site-packages\tqdm-*.dist-info` |

其余依赖（httpx、pydantic、shapely、networkx、imageio、wordfreq 等）的许可证同样保留在
`python\Lib\site-packages\<包名>-<版本>.dist-info\licenses\` 下。

## 没有随包分发的内容

- **识别模型 `longwayxu/xiaomi-ocr-0:bf16`**：由第三方在 Ollama 模型库发布，本包不含其权重，
  首次运行时由用户主动下载；其许可和使用条款归发布者。
- 任何用户的票据图片或识别结果。
