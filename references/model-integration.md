# 模型接入与脚本调用

## 首次安装(只做一次)

第一次使用前,运行安装脚本把 `base_url` 和 `api_key` 写入 `scripts/config.local`:

```bash
python <技能目录>/scripts/setup.py \
  --base-url "https://api.thetaio.tech/v1" \
  --api-key "<你的密钥>"
```

省略参数时会交互式提问。脚本是幂等的: 已有配置时直接跳过,不会重复安装;需要修改时加 `--force`。配置只写入 `scripts/config.local`(`.gitignore` 已忽略)。

## 配置优先级

图片脚本按以下顺序读取配置:

1. 环境变量: `THETAIO_BASE_URL`、`THETAIO_API_KEY`、`THETAIO_MODEL`
2. 兼容变量: `IMAGE_BASE_URL`、`IMAGE_API_KEY`、`IMAGE_MODEL`、`OPENAI_API_KEY`
3. `scripts/config.local`(由安装脚本生成)
4. `scripts/config`
5. 默认值: `base_url=https://api.thetaio.tech/v1`, `model=gpt-image-2.6-flare`

不要把真实密钥写进 `SKILL.md` 或参考文件。需要手动配置时,复制 `scripts/config.example` 为 `scripts/config.local`。

## 运行依赖

运行环境需要:

- `python`
- Python 包: `Pillow`(压缩脚本使用;同时用于参考图上传前的自动压缩。未安装时生图仍可用,但超过阈值的参考图会原样上传,不再自动瘦身)

缺依赖时先安装依赖,不要改脚本逻辑:

```bash
python -m pip install Pillow
```

## 模型配置

默认通过 ThetaIO 网关调用,可用模型以网关列表为准:

```bash
python <技能目录>/scripts/generate_image.py --list-models
```

实测返回(`gpt-image-2.6` 全系列):

- `gpt-image-2.6`
- `gpt-image-2.6-flare`
- `gpt-image-2.6-sunburst`

默认模型是 `gpt-image-2.6-flare`。老的 `gpt-image-2` 是别名,仍可用(网关映射到 `gpt-image-2.6-flare`);日志里出现映射后的名字属正常,不要当成错误。

不要静默替换为其他模型 ID。显式配置示例:

```bash
export THETAIO_API_KEY="你的密钥"
export THETAIO_BASE_URL="https://api.thetaio.tech/v1"
export THETAIO_MODEL="gpt-image-2.6-flare"
```

用户若自带其他 OpenAI Images 兼容服务商,把 `base_url` 和 `model` 换成对方的即可;只要接口支持 `/images/generations`,本技能可直接调用。不要主动替用户切换服务商。

## 尺寸

网关只接受像素尺寸 `宽x高`,默认 `2048x2048`; 传 `1K`/`2K`/`4K` 会直接 400(`图片尺寸无效`)。

| 写法 | 实际输出 | 适用 |
| --- | --- | --- |
| `2048x2048`(默认) | 方图 | 常规封面、知识卡、发布图 |
| `1536x2048` | 竖版 3:4 | 小红书、竖版海报 |
| `1024x1536` | 竖版 2:3 | 竖版插画 |
| `1536x1024` | 横版 3:2 | 封面、Banner |
| `2048x1152` | 横版 16:9 | 视频封面 |
| `4096x4096` | 超大图 | 高清打印、大图、二次裁切 |

画幅比例由宽高决定,提示词里的比例描述要与尺寸一致。上限约 **单边 ≤ 8192、总像素 ≤ 64Mi**,超出网关返回 400。

## 请求方式(同步优先,异步已关闭)

**当前只有同步可用**,脚本默认 `sync`; `auto` 保留但等同 `sync`,`async` 会失败(中转站已关闭异步链路)。

| 值 | 行为 |
| --- | --- |
| `sync`(默认) | 一次请求等到出图,**默认最多等 480 秒(8 分钟)**,`--timeout` 可调,期间连接保持 |
| `auto` | 等同 `sync`,仅为兼容旧调用保留 |
| `async` | 已关闭。出图后要向外网拉图、写存储桶、再返回链接,存储桶带宽与维护成本扛不住 |

同步并发上限(中转站实测):

| 请求类型 | 建议并发 | 硬上限 |
| --- | --- | --- |
| 纯文字生图 | 10~20 | ~100 |
| 带参考图 / 局部编辑 | 5~10 | 30~50 |

并发 20 以内最稳;超过硬上限会排队、超时,并挤占其他客户的带宽。

**多附件和长提示词任务本来就要等**: 3 张以上参考图或长提示词单张 2~5 分钟是正常的(实测 3 张约 60s、6 张约 93s、10 张约 169s、30 张约 285s),并发时更长。客户问"怎么这么久"时先解释这是接口特性、不是卡死; 只有在等满 480 秒、或网关明确返回 4xx/5xx(`477` 上游失败、`400` 拒答)时才考虑放弃或重试。**不要用调低 `--timeout` 的方式让失败来得更快**,也不要一超时立刻重试——同步链路没有任务号,重试会再发一次完整请求再计一次费。

用户问起异步为什么不能用,用这段话解释:

> 异步链路现在是停的: 出完图要先把图从外网拉回来、存进存储桶,再把链接返回给你,存储桶带宽和维护成本都跟着涨。同步已经能稳定出图,并发也够用,咱们先用同步; 确实有必须异步的场景,我帮你反馈给中转站评估开放。

## 上传前自动压缩

- 单张参考图 **> 2MB**,或压完之后请求体合计 **> 3MB** 时,全部参考图重编码为体积更小的格式。
- 格式在**无损 WebP** 与 **JPEG q90** 之间取字节数更小者,分辨率不变。
- `--mask` 蒙版永远原样上传(必须保留 PNG 透明通道)。
- 关闭用 `--no-compress`,固定格式用 `--compress-format jpeg|webp`。
- 用户问会不会掉画质: 分辨率完全不变,画质肉眼无损; 而且请求体越小上游返回越快,整单出图更快——这是工程化测试过的结论。

## 单张生图

文生图:

```bash
python <技能目录>/scripts/generate_image.py \
  --prompt "<提示词>" \
  --output "<输出目录>/raw/01.png" \
  --size 2048x2048
```

图生图:

```bash
python <技能目录>/scripts/generate_image.py \
  --prompt "<提示词>" \
  --image "<参考图>" \
  --output "<输出目录>/raw/01.png" \
  --size 2048x2048
```

局部编辑(透明 PNG 蒙版,透明像素标记可编辑区域):

```bash
python <技能目录>/scripts/generate_image.py \
  --image "<原图>" \
  --mask "<蒙版.png>" \
  --prompt "<修改说明>" \
  --output "<输出目录>/raw/01.png"
```

多参考图(同步请求,一次最多 15 张):

```bash
python <技能目录>/scripts/generate_image.py \
  --prompt "<提示词>" \
  --image "<参考图1>" --image "<参考图2>" --image "<参考图3>" \
  --output "<输出目录>/raw/01.png" \
  --size 2048x2048
```

> `--image` 可重复传入,但**单次请求上限 15 张**(ThetaIO 自定义上限); 超过会直接报错,请拆分成多个任务。
> **不建议贴上限使用**: 一般 **6~8 张参考图就足够**,张数越多出图越慢、也越容易触发上游风控。
> 参考图上传前会自动做体积判断: 单张 > 2MB 或请求体 > 3MB 时重编码为体积更小的格式(保留原分辨率); 原样上传用 `--no-compress`。

## 批量生图

优先使用 `scripts/batch_generate.py`(默认 `--mode sync` 同步执行; 支持并发,且**每个任务可携带多张参考图**)。`--workers` 一般 2~8,带参考图建议 5~10,不要超过 20:

```bash
python <技能目录>/scripts/batch_generate.py \
  --batch "<输出目录>/tasks.json" \
  --workers 2 \
  --result "<输出目录>/batch_result.json"
```

只校验任务文件、不调用接口:

```bash
python <技能目录>/scripts/batch_generate.py --batch "<输出目录>/tasks.json" --validate-only
```

## 生成后压缩

压缩不调用图片接口,不需要 API Key。只有用户明确要求压缩、转格式或发布包时才执行:

```bash
python <技能目录>/scripts/compress_image.py \
  "<输出目录>/raw" \
  --output "<输出目录>/compressed" \
  --format webp \
  --quality 80
```

如果要递归处理子目录,增加 `--recursive`。如果要输出机器可读结果,增加 `--json`。

## 任务文件字段

每项必须有:

- `output`: 输出图片路径,可写绝对路径或相对 `tasks.json` 所在目录的路径
- `prompt` 或 `prompt_file`: 二选一

可选字段:

- `size`: 像素 `宽x高`,默认 `2048x2048`; 不支持 `1K`/`2K`/`4K`
- `model`: 可选,默认 `gpt-image-2.6-flare`;用 `--list-models` 查到的 ID,或自带服务商对应的模型名
- `ref`: 单张参考图路径(旧字段); 存在时走图生图
- `refs`: 参考图路径数组,单次请求一次携带,**最多 15 张**(ThetaIO 自定义上限,一般 6~8 张足够); 与 `ref` 同时出现时以 `refs` 为准
- `negative_prompt`: 会追加到提示词末尾,因为多数 OpenAI 兼容图片接口不支持单独的负向参数

## 失败处理

- 未配置 API 密钥: 停止并要求用户设置环境变量或运行 `scripts/setup.py`
- HTTP 400 `图片尺寸无效`: 说明尺寸不是像素形式,改成 `宽x高`(见「尺寸」)
- HTTP 400 但正文是模型的反问(例如“请告诉我知识卡的主题”): 说明提示词信息不够,补全提示词重试,不要原样重发
- HTTP 477 `上游图片任务失败或需要审核`: 换一种更具体、更温和的提示词重试一次; 连续 477 就停下报告,不要原样死磕
- API 返回 200 但没有图片数据: 视为失败,记录响应前 1000 字符
- 参考图不存在: 直接失败,不要自动改成文生图
- 批量任务中一张失败: 在 `batch_result.json` 记录失败项,不要伪造成功产物
- 模型名不可用: 报告接口返回的真实错误,不要自行换模型
- 压缩失败: 报告 `compress_image.py` 的真实错误,不要删除或覆盖原图
- 不要在任何错误输出里暴露 API Key 或 `Authorization` 头
