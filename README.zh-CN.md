# MarkItDown

[English](README.md) | [简体中文](README.zh-CN.md)

[![PyPI](https://img.shields.io/pypi/v/markitdown.svg)](https://pypi.org/project/markitdown/)
![PyPI - Downloads](https://img.shields.io/pypi/dd/markitdown)

> 本文档是 [microsoft/markitdown](https://github.com/microsoft/markitdown) 英文 README 的完整中文翻译，对应主分支提交 [`3ad018d`](https://github.com/microsoft/markitdown/commit/3ad018d01cdd2227f8e0942c18b199df547503b5)（2026-12-14，最新发布版本为 v0.1.10；翻译日期：2027-01-01）。原文采用 MIT 许可证；文中命令、代码、链接地址与专有名词均保留原文写法，仅将代码块中的注释译为中文。

> [!IMPORTANT]
> MarkItDown 以当前进程的权限执行 I/O 操作。与 open() 或 requests.get() 类似，它可以访问该进程本身能够访问的资源。在不受信任的环境中，请务必净化输入，并只调用你的用例所需的最小范围 convert_* 函数（例如 convert_stream() 或 convert_local()）。更多信息请参阅文档中的[安全注意事项](#安全注意事项)一节。

MarkItDown 是一个轻量级 Python 工具，用于将各种文件转换为 Markdown，以便供 LLM 及相关文本分析流水线使用。在这方面，它最接近 [textract](https://github.com/deanmalmgren/textract)，但更侧重于以 Markdown 形式保留重要的文档结构和内容（包括标题、列表、表格、链接等）。虽然输出通常相当美观、易于阅读，但它主要面向文本分析工具消费，因此对于追求高保真度、供人阅读的文档转换场景，它可能并非最佳选择。

MarkItDown 目前支持转换以下内容：

- PDF
- PowerPoint
- Word
- Excel
- 图片（EXIF 元数据与图像描述）
- 音频（EXIF 元数据与语音转写）
- HTML
- 基于文本的格式（CSV、JSON、XML）
- ZIP 文件（遍历其中内容）
- YouTube URL
- EPub
- ……以及更多！

注意：图像描述和语音转写依赖由 Web 托管的服务。

## 为什么选择 Markdown？

Markdown 与纯文本极为接近，标记和格式极少，但仍能表达重要的文档结构。主流 LLM（例如 OpenAI 的 GPT-4o）天生就会“说” Markdown，并且常常会在回复中自发使用 Markdown。这表明它们接受过大量 Markdown 格式文本的训练，能够很好地理解这种格式。附带的好处是，Markdown 约定还具有很高的 token 效率。

## 前置条件

MarkItDown 需要 Python 3.10 至 3.14。建议使用虚拟环境，以避免依赖冲突。

使用标准 Python 安装时，可以用以下命令创建并激活虚拟环境：

```bash
python -m venv .venv
source .venv/bin/activate
```

如果使用 `uv`，可以用以下命令创建虚拟环境：

```bash
uv venv --python=3.12 .venv
source .venv/bin/activate
# 注意：在此虚拟环境中安装软件包时，务必使用 'uv pip install'，而不是直接使用 'pip install'
```

如果使用 Anaconda，可以用以下命令创建虚拟环境：

```bash
conda create -n markitdown python=3.12
conda activate markitdown
```

## 安装

要安装 MarkItDown，请使用 pip：`pip install 'markitdown[all]'`。也可以从源码安装：

```bash
git clone git@github.com:microsoft/markitdown.git
cd markitdown
pip install -e 'packages/markitdown[all]'
```

## 用法

### 命令行

```bash
markitdown path-to-file.pdf > document.md
```

也可以使用 `-o` 指定输出文件：

```bash
markitdown path-to-file.pdf -o document.md
```

还可以通过管道传入内容：

```bash
cat path-to-file.pdf | markitdown
```

### 可选依赖

MarkItDown 提供可选依赖，用于启用对各种文件格式的支持。本文前面通过 `[all]` 选项安装了全部可选依赖。不过，你也可以单独安装它们，以便更精细地控制。例如：

```bash
pip install 'markitdown[pdf, docx, pptx]'
```

只会安装 PDF、DOCX 和 PPTX 文件所需的依赖。

目前可用的可选依赖如下：

* `[all]` 安装全部可选依赖
* `[pptx]` 安装 PowerPoint 文件所需的依赖
* `[docx]` 安装 Word 文件所需的依赖
* `[xlsx]` 安装 Excel 文件所需的依赖
* `[xls]` 安装旧版 Excel 文件所需的依赖
* `[pdf]` 安装 PDF 文件所需的依赖
* `[outlook]` 安装 Outlook 邮件所需的依赖
* `[az-doc-intel]` 安装 Azure Document Intelligence 所需的依赖
* `[az-content-understanding]` 安装 Azure Content Understanding 所需的依赖
* `[audio-transcription]` 安装 wav 和 mp3 文件音频转写所需的依赖
* `[youtube-transcription]` 安装获取 YouTube 视频转写内容所需的依赖

### 插件

MarkItDown 还支持第三方插件。插件默认处于禁用状态。要列出已安装的插件：

```bash
markitdown --list-plugins
```

要启用插件，请使用：

```bash
markitdown --use-plugins path-to-file.pdf
```

要查找可用的插件，请在 GitHub 上搜索话题标签 `#markitdown-plugin`。要开发插件，请参阅 `packages/markitdown-sample-plugin`。

#### markitdown-ocr 插件

`markitdown-ocr` 插件为 PDF、DOCX、PPTX 和 XLSX 转换器增加 OCR 支持，利用 LLM Vision 从内嵌图片中提取文本——沿用 MarkItDown 已用于图像描述的同一套 `llm_client` / `llm_model` 模式。无需引入新的机器学习库或二进制依赖。

**安装：**

```bash
pip install markitdown-ocr
pip install openai  # 或任意兼容 OpenAI 的客户端
```

**用法：**

传入与图像描述相同的 `llm_client` 和 `llm_model`：

```python
from markitdown import MarkItDown
from openai import OpenAI

md = MarkItDown(
    enable_plugins=True,
    llm_client=OpenAI(),
    llm_model="gpt-4o",
)
result = md.convert("document_with_images.pdf")
print(result.markdown)
```

如果未提供 `llm_client`，插件仍会加载，但 OCR 会被静默跳过，转而使用标准的内置转换器。

详细文档请参阅 [`packages/markitdown-ocr/README.md`](packages/markitdown-ocr/README.md)。

### Azure Content Understanding

[Azure Content Understanding](https://learn.microsoft.com/azure/ai-services/content-understanding/) 提供更高质量的转换，支持结构化字段提取（YAML front matter）、多模态输入（文档、图片、音频、视频）以及可配置的分析器。

安装：`pip install 'markitdown[az-content-understanding]'`

#### 何时使用 Content Understanding

当你需要内置转换器或 Document Intelligence 转换器无法提供的能力时，Content Understanding 是理想选择：

- **音频和视频文件**——对于视频，CU 是唯一选项；对于音频，它是更高质量的云端选项。内置转换器不支持视频，且仅提供基础的音频转写。
- **结构化字段提取**——[预构建](https://learn.microsoft.com/azure/ai-services/content-understanding/concepts/prebuilt-analyzers)或[自定义](https://learn.microsoft.com/azure/ai-services/content-understanding/how-to/customize-analyzer-content-understanding-studio?tabs=portal)分析器可提取领域特定字段（发票金额、收据日期、合同条款），并将其序列化为 YAML front matter。内置转换器和 Doc Intel 集成均不暴露字段。
- **更高质量的文档提取**——针对扫描版 PDF、复杂表格和多页文档，提供基于云端的版面分析与 OCR。
- **统一 API 处理所有模态**——一个 `cu_endpoint` 即可处理文档、图片、音频和视频，并自动路由到相应的分析器。

| 能力 | 内置转换器 | Azure Document Intelligence | Azure Content Understanding |
|------------|---------------------|-----------------------------|-----------------------------|
| 文档转换 | 离线、按格式提取 | 云端版面提取 | 云端多模态提取 |
| 结构化字段 | 不可用 | 来自模型或查询字段的 YAML front matter | 来自分析器字段的 YAML front matter |
| 自定义分析器/模型 | 不可用 | 通过 `docintel_model_id` 支持 | 通过 `cu_analyzer_id` 支持 |
| 音频和视频 | 基础音频，不支持视频 | 不支持 | 音频和视频分析器 |
| 成本 | 仅本地计算 | 按量计费的 Azure API 调用 | 按量计费的 Azure API 调用 |

**CLI：**

```bash
markitdown path-to-file.pdf --use-cu --cu-endpoint "<content_understanding_endpoint>"
```

也可以将终结点一次性设置到环境变量中，这样调用方只需提供 `--use-cu`：

```bash
export MARKITDOWN_CU_ENDPOINT="<content_understanding_endpoint>"
markitdown path-to-file.pdf --use-cu
```

**Python API：**

```python
from markitdown import MarkItDown

# 零配置——按文件类型自动选择分析器
md = MarkItDown(cu_endpoint="<content_understanding_endpoint>")
result = md.convert("report.pdf")   # 文档 → prebuilt-documentSearch
result = md.convert("meeting.mp4")  # 视频 → prebuilt-videoSearch
result = md.convert("call.wav")     # 音频 → prebuilt-audioSearch
print(result.markdown)
```

**使用自定义分析器**（用于提取领域特定字段）：

```python
md = MarkItDown(
    cu_endpoint="<content_understanding_endpoint>",
    cu_analyzer_id="my-invoice-analyzer",
)
result = md.convert("invoice.pdf")
print(result.markdown)
# 输出包含带有已提取字段的 YAML front matter：
# ---
# contentType: document
# fields:
#   VendorName: CONTOSO LTD.
#   InvoiceDate: '2019-11-15'
# ---
# <!-- page 1 -->
# ...
```

设置 `cu_analyzer_id` 后，转换器会根据分析器支持的模态，自动将其限定到兼容的文件类型。不兼容的类型（例如用文档分析器处理音频文件）会自动路由到默认的预构建分析器。

**费用提示：** 对经由 CU 路由的格式，每次调用 `convert()` 都会产生一次计费的 Azure API 调用。可使用 `cu_file_types` 限制哪些格式走 CU：

```python
from markitdown.converters import ContentUnderstandingFileType

md = MarkItDown(
    cu_endpoint="<content_understanding_endpoint>",
    cu_file_types=[ContentUnderstandingFileType.PDF],  # 仅 PDF 使用 CU
)
```

有关 Azure Content Understanding 的更多信息，请参阅[此处](https://learn.microsoft.com/azure/ai-services/content-understanding/)。

### Azure Document Intelligence

要使用 Microsoft Document Intelligence 进行转换：

```bash
export AZURE_API_KEY="<document_intelligence_api_key>"
markitdown path-to-file.pdf -o document.md -d -e "<document_intelligence_endpoint>"
```

也可以将终结点一次性设置到环境变量中，这样调用方只需提供 `-d`：

```bash
export MARKITDOWN_DOCINTEL_ENDPOINT="<document_intelligence_endpoint>"
markitdown path-to-file.pdf -o document.md -d
```

如果未设置 `AZURE_API_KEY`，MarkItDown 会使用 `DefaultAzureCredential`。

可以在 CLI 中选择模型、配置分析附加功能或请求字段：

```bash
markitdown document.pdf --use-docintel \
  --endpoint "<document_intelligence_endpoint>" \
  --docintel-model-id prebuilt-layout \
  --docintel-features "ocrHighResolution,styleFont" \
  --docintel-query-fields "Title,Author"
```

默认不启用任何分析附加功能。使用 `--docintel-features` 可主动启用，或使用 `--docintel-features none` 明确要求不启用任何附加功能。分析附加功能和查询字段仅适用于 OCR 支持的输入，例如 PDF 和图片。

可用的功能值为 `barcodes`、`formulas`、`keyValuePairs`、`languages`、`ocrHighResolution` 和 `styleFont`。其中 `formulas`、`ocrHighResolution` 和 `styleFont` 功能会产生额外费用；`queryFields` 附加功能同样收费，且其定价方式与其他附加功能不同。详情请参阅 [Document Intelligence 附加功能文档](https://learn.microsoft.com/azure/ai-services/document-intelligence/concept/add-on-capabilities?view=doc-intel-4.0.0)和[定价](https://azure.microsoft.com/pricing/details/document-intelligence/)。

有关如何创建 Azure Document Intelligence 资源的更多信息，请参阅[此处](https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/how-to-guides/create-document-intelligence-resource?view=doc-intel-4.0.0)。

### Python API

Python 中的基本用法：

```python
from markitdown import MarkItDown

md = MarkItDown(enable_plugins=False) # 设为 True 以启用插件
result = md.convert("test.xlsx")
print(result.markdown)
```

在 Python 中使用 API 密钥进行 Document Intelligence 转换：

```python
from azure.core.credentials import AzureKeyCredential
from markitdown import MarkItDown

md = MarkItDown(
    docintel_endpoint="<document_intelligence_endpoint>",
    docintel_credential=AzureKeyCredential("<document_intelligence_api_key>"),
)
result = md.convert("test.pdf")
print(result.markdown)
```

省略 `docintel_credential` 时，如果已设置 `AZURE_API_KEY`，则使用该密钥；否则使用 `DefaultAzureCredential`。

配置模型、分析附加功能和结构化查询字段：

```python
from azure.ai.documentintelligence.models import DocumentAnalysisFeature
from markitdown import MarkItDown

md = MarkItDown(
    docintel_endpoint="<document_intelligence_endpoint>",
    docintel_model_id="prebuilt-layout",
    docintel_features=[
        DocumentAnalysisFeature.OCR_HIGH_RESOLUTION,
        DocumentAnalysisFeature.STYLE_FONT,
    ],
    docintel_query_fields=["Title", "Author"],
)
result = md.convert("test.pdf")
print(result.markdown)
```

省略 `docintel_features` 或将其设为 `docintel_features=[]`，即表示不请求任何分析附加功能。提供查询字段时，MarkItDown 会自动启用必需的 `queryFields` 附加功能。返回结构化字段的模型会将这些字段作为 YAML front matter 前置到 Markdown 内容之前。单个文档使用顶层 `fields` 映射。当服务返回多个文档时，front matter 中会改为按服务返回顺序排列的 `documents` 列表，并为每个文档提供独立的 `fields` 映射。没有提取到字段的文档会在该列表中保留一个空映射；当所有文档的字段都为空时，不会输出 front matter。选择组（selection groups）以所选值列表的形式表示。

要使用大语言模型生成图像描述（目前仅适用于 pptx 和图片文件），请提供 `llm_client` 和 `llm_model`：

```python
from markitdown import MarkItDown
from openai import OpenAI

client = OpenAI(max_retries=5)
md = MarkItDown(llm_client=client, llm_model="gpt-4o", llm_prompt="optional custom prompt")
result = md.convert("example.jpg")
print(result.markdown)
```

`max_retries` 控制 OpenAI 客户端对可重试错误的自动重试次数（默认为 2）；设为 `5` 时，最多可进行六次带退避的尝试。请参阅 [OpenAI SDK 重试文档](https://github.com/openai/openai-python#retries)。

只要任意一次尝试成功，图像转换就会正常继续。如果客户端在耗尽重试次数后仍然抛出错误，或遇到不可重试的错误，MarkItDown 会尝试其他适用的转换器；仅当所有转换器都失败时，才会抛出 `FileConversionException`。

### Docker

```sh
docker build -t markitdown:latest .
docker run --rm -i markitdown:latest < ~/your-file.pdf > output.md
```

## 贡献

在开始重要工作之前，请先阅读[可以贡献的内容](#可以贡献的内容)，其中说明了本仓库的范围之内和之外的事项。

本项目欢迎各种贡献和建议。大多数贡献要求你同意一份贡献者许可协议（Contributor License Agreement，CLA），声明你有权授予我们使用你的贡献的权利，并且确实这样做。详情请访问 [https://cla.opensource.microsoft.com](https://cla.opensource.microsoft.com)。

当你提交拉取请求（pull request）时，CLA 机器人会自动判断你是否需要提供 CLA，并为该 PR 添加相应的标记（例如状态检查、评论）。只需按照机器人提供的说明操作即可。在所有使用本 CLA 的仓库中，你只需完成一次该流程。

本项目已采用 [Microsoft 开源行为准则](https://opensource.microsoft.com/codeofconduct/)。更多信息请参阅[行为准则常见问题](https://opensource.microsoft.com/codeofconduct/faq/)，如有其他问题或意见，请联系 [opencode@microsoft.com](mailto:opencode@microsoft.com)。

### 可以贡献的内容

MarkItDown 是一个用于将文件转换为 Markdown 的 Python 工具，供 LLM 及相关文本分析流水线使用。本仓库旨在提供可集成到其他系统中的 Python 库，而不是构建在这些库之上的终端用户应用。

#### 范围内

- 提升现有转换器的保真度（新增格式会谨慎考虑——尤其是会引入新依赖的格式。大多数情况下，新格式更适合通过[第三方插件](#在不修改本仓库的情况下扩展-markitdown)来支持。）
- 缺陷修复、性能改进和安全修复
- `markitdown` 命令行界面
- `markitdown-mcp` 软件包
- 测试、文档和开发者工具

#### 范围外

我们无法接受额外的应用、服务或服务器。包括：

- Web 服务器、REST 或 HTTP API，以及托管转换服务
- Web 前端和基于浏览器的用户界面
- 桌面和移动应用（PyQt、PySide、Tkinter、Electron、Flutter 等）

这类项目确实很有价值，我们更希望看到它们蓬勃发展，而不是拒之门外。如果你有兴趣为 MarkItDown 提供 Web 服务、API 或图形界面应用，请将其作为独立软件包或项目来维护，并依赖 [PyPI 上的 `markitdown`](https://pypi.org/project/markitdown/)。

### 在不修改本仓库的情况下扩展 MarkItDown

MarkItDown 支持第三方插件，因此对新格式的支持可以独立于本仓库发布和安装：

```sh
markitdown --list-plugins
markitdown --use-plugins path-to-file.pdf
```

请参阅 `packages/markitdown-sample-plugin` 开始开发，并为你的仓库添加 `#markitdown-plugin` 标签，以便他人找到它。

### 如何贡献

你可以通过查看 issue 或帮助审查 PR 来参与贡献。我们还把一些 issue 标记为 'open for contribution'，把一些 PR 标记为 'open for reviewing'，以促进社区贡献。这些标签仅供参考；只要属于上述范围内的贡献，都欢迎提交。

<div align="center">

|            | 全部                                                          | 特别需要社区帮助                                                                                                      |
| ---------- | ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------- |
| **Issue** | [全部 Issue](https://github.com/microsoft/markitdown/issues) | [开放贡献的 Issue](https://github.com/microsoft/markitdown/issues?q=is%3Aissue+is%3Aopen+label%3A%22open+for+contribution%22) |
| **PR**    | [全部 PR](https://github.com/microsoft/markitdown/pulls)     | [开放审查的 PR](https://github.com/microsoft/markitdown/pulls?q=is%3Apr+is%3Aopen+label%3A%22open+for+reviewing%22)              |

</div>

### 运行测试与检查

- 进入 MarkItDown 软件包目录：

  ```sh
  cd packages/markitdown
  ```

- 在当前环境中安装 `hatch` 并运行测试：

  ```sh
  pip install hatch  # 其他安装 hatch 的方式：https://hatch.pypa.io/dev/install/
  hatch shell
  hatch test
  ```

  （替代方案）使用已安装全部依赖的 Devcontainer：

  ```sh
  # 在 Devcontainer 中重新打开项目并运行：
  hatch test
  ```

- 提交 PR 前运行 pre-commit 检查：`pre-commit run --all-files`

### 安全注意事项

MarkItDown 以当前进程的权限执行 I/O 操作。与 `open()` 或 `requests.get()` 类似，它会访问该进程本身能够访问的资源。

**净化输入：** 不要将不受信任的输入直接传给 MarkItDown。如果输入的任一部分可能由不受信任的用户或系统控制（例如在托管应用或服务端应用中），则必须在调用 MarkItDown 之前对其进行校验和限制。根据你的环境，这可能包括限制文件路径、限制 URI 协议和网络目标，以及阻止访问私有地址、回环地址、链路本地地址或元数据服务地址。

**只调用你需要的转换方法：** 优先使用最适合你的用例、范围最窄的转换 API。MarkItDown 的 `convert()` 方法有意设计得较为宽松，可以处理本地文件、远程 URI 和字节流。如果你的应用只需要读取本地文件，请改用 `convert_local()`。如果需要对 URI 获取过程进行更多控制，请自行调用 `requests.get()`，并将响应对象传给 `convert_response()`。若需要最大程度的控制，请打开待转换输入的流，并调用 `convert_stream()`。

尽管 MarkItDown 会施加一些资源限制，但调用方仍需负责配置进程或沙箱限制，以防资源耗尽。

此外，图像描述、语音转写、Azure Document Intelligence 和 Azure Content Understanding 依赖 Web 托管服务才能工作。如果只需本地操作，请仅安装你确实需要使用的可选依赖。

## 商标

本项目可能包含项目、产品或服务的商标或徽标。对 Microsoft 商标或徽标的授权使用，受 [Microsoft 商标与品牌指南](https://www.microsoft.com/en-us/legal/intellectualproperty/trademarks/usage/general)约束，并且必须遵守该指南。在本项目的修改版本中使用 Microsoft 商标或徽标，不得引起混淆或暗示 Microsoft 的赞助。任何第三方商标或徽标的使用均受相应第三方的政策约束。
