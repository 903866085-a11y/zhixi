# 知隙

知隙是一个在本机运行的研究工具：把一批 PDF 文献解析成结构化摘要卡，识别研究缺口，并生成带原文证据页码的选题建议。

> 这是需要在本机运行的软件，不是在线网站。GitHub Pages 只能托管静态页面，无法运行本项目依赖的 Python 服务。

## 在线界面演示

不安装也可以先看界面与操作流程（静态原型，模拟数据，不解析真实文件）：

<https://903866085-a11y.github.io/zhixi/>

这只是交互原型，不是真实分析；真实使用请按下面的步骤在本机运行。

## 功能

- 批量导入 PDF（拖拽或点选），逐篇显示解析、摘要卡与批次状态，失败时给出具体原因
- 生成结构化摘要卡，识别研究缺口，并校验证据能否回到原文
- 在评审工作台采纳或驳回缺口，生成选题建议（研究问题、立项依据、创新点、研究设计建议）
- 导出 Markdown / Word / PDF 三种格式的选题建议书
- 扫描件可通过 DeepSeek OCR 兜底（按页计费，可在设置中关闭）
- 历史记录、完成任务、同内容重复检测

## 环境要求

- Python 3.9 或更高版本
- 能访问你所配置的模型 API
- macOS / Windows / Linux

## 快速开始

### 推荐：使用虚拟环境（macOS / Linux / Windows）

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows 使用 .venv\Scripts\activate
python -m pip install -r requirements.txt
python mvp/app/server.py
```

然后打开 <http://127.0.0.1:8765>。虚拟环境可以把依赖与系统 Python 隔离，避免“externally-managed-environment”等安装限制。

### macOS：双击启动

依赖已经安装在当前 `python3` 中时，可以直接双击 `启动知隙.command`。若系统提示无法打开，右键文件 → 打开；也可以在终端执行：

```bash
chmod +x 启动知隙.command
./启动知隙.command
```

浏览器会自动打开 <http://127.0.0.1:8765>。启动脚本会自动寻找依赖齐全的 Python；如果当前是 Python 3.9，会安装兼容的 reportlab 4.2.5。

如果之前用的是虚拟环境，请先 `source .venv/bin/activate`，再执行 `./启动知隙.command`，让脚本使用虚拟环境里的 Python。

### 离线演示（不调用真实模型）

```bash
LLM_MODE=mock python3 mvp/app/server.py
```

离线模式用于查看界面与流程，不会产生 API 费用，也不代表真实模型的分析质量。

## 配置模型

打开页面右上角「设置」，填写：

| 项 | DeepSeek 示例 |
| --- | --- |
| Base URL | `https://api.deepseek.com` |
| 模型名 | `deepseek-chat` |
| API Key | 你的密钥 |

保存后即可使用。任何兼容 OpenAI `/chat/completions` 的服务都可以填入；扫描件 OCR 使用 DeepSeek 的 `/v1/tools/ocr` 接口。

也可以在启动时用环境变量配置（页面设置优先）：

```bash
LLM_MODE=real LLM_BASE_URL=https://api.deepseek.com LLM_API_KEY=你的密钥 LLM_MODEL=deepseek-chat python3 mvp/app/server.py
```

请勿把密钥写进任何会被提交的文件。

## 使用流程

1. 新建分析，填写研究主题。
2. 导入 PDF，等待逐篇解析与摘要卡完成。
3. 在评审工作台勾选要采纳的缺口，生成选题。
4. 在预览页导出 Markdown / Word / PDF，或点击「完成任务」结束本次分析。

## 数据、隐私与费用

- 上传的 PDF 与 SQLite 数据库保存在本机 `mvp/data/`，该目录已被 `.gitignore` 排除，不会进入仓库。
- API Key 只保存在本机 `mvp/data/zhixi.db`，页面显示时会打码；本工具不会把 Key 上传到任何地方。请勿把 `mvp/data/` 提交、打包或发给他人。
- 分析时，文献文本（启用 OCR 时还包括扫描页）会发送到你配置的第三方 API（默认 DeepSeek）。请勿上传涉密、未发表或不便外发的材料。
- OCR 按 DeepSeek 价格约 $0.225 / 1000 页计费，人民币折算汇率由 `USD_CNY` 控制（默认 7.2）；单次分析成本上限默认 ¥5，可用 `COST_LIMIT_CNY` 调整。关闭 OCR 不产生 OCR 费用。
- 本工具无账户、无云端存储。

## 常见问题

**为什么不能直接用 GitHub Pages 打开？**

本项目后端是本地 Python 服务（HTTP + SQLite + PDF 解析），GitHub Pages 只能托管静态网页。请按上面的步骤在本机运行。

**端口 8765 被占用怎么办？**

换一个端口启动，然后打开对应地址：

```bash
ZHIXI_PORT=8766 python3 mvp/app/server.py
```

**扫描件提示无法读取？**

在「设置」中开启 OCR 并配置 DeepSeek Key。OCR 会把整份 PDF 发送到 DeepSeek，只采用无文本页的识别结果；OCR 文本的证据页码需要人工核对原文。

**导出的 PDF 中文字体不对？**

程序会优先使用 `PDF_FONT_PATH` 指定的 TTF 中文字体，找不到时回退到 reportlab 内置的 STSong-Light。可以这样指定字体：

```bash
PDF_FONT_PATH=/path/to/你的字体.ttf python3 mvp/app/server.py
```

**macOS 提示“无法打开，因为无法验证开发者”？**

右键 `启动知隙.command` → 打开；或到「系统设置 → 隐私与安全性」中允许打开。

**API Key 会不会被上传？**

不会。仓库不包含 `mvp/data/`，代码中也没有硬编码密钥。如果你怀疑密钥已经泄露，请立即到模型服务商后台吊销并重新生成；仅删除仓库中的文件并不能消除 Git 历史中的记录。

## 目录结构

```text
mvp/app/             Python 后端（HTTP 服务、PDF 解析、分析与导出）
mvp/static/          前端页面
启动知隙.command      macOS 一键启动脚本
requirements.txt     Python 依赖
```

## 版本与许可

当前为 MVP v0.9（2026-12-01）。

仓库暂未附带开源许可证；在添加许可证前，默认保留所有权利。如果希望他人自由使用、修改和分发，建议添加 MIT 或 Apache-2.0 许可证。
