# 分卷 ZIP 续传测算与 TIFF 校验下载服务

外业站把测绘图打成 **32 位分卷 ZIP**（`.z01 … .zNN` + 末卷 `.zip`），断线后
每卷只能从已收到的字节后续传。档案员只急用其中几张 TIFF。本服务读取**只读
挂载**的已收分卷，回答两个问题：

1. 选定的每张图，**每个卷最少还要收多少字节**才能拿到它；
2. 图收齐后，**Deflate 解码长度与 CRC32 均通过**才允许下载原件。

成员正文一律以固定大小分块流式处理，**峰值内存不随图片大小增长**（实测
256 KiB 与 8 MiB 图片的 Python 峰值内存完全相同，约 328 KiB）。

## 约束与范围

- 仅支持 32 位分卷 ZIP；出现 32 位饱和字段或 ZIP64 EOCD 定位器时返回
  `unsupported_format`。
- 成员压缩方式仅支持 Deflate（method=8）；其余方式在该图上标记
  `header_corrupt`，不影响其他图。
- 中央目录完整保留在末卷；末卷 EOCD/中央目录缺损时**整单退回**（422），
  并说明原因，不会给出不可靠的测算。
- 本地文件头（LFH）携带成员大小；服务按 LFH 确定正文范围。
- 服务对挂载目录只读，从不写入分卷。

## 启动

```bash
docker compose up --build
# 分卷放在 ./data/volumes 下（compose 以 :ro 只读挂入 /data/volumes）
```

镜像以非 root 用户运行，容器根文件系统为只读，健康检查走 `/healthz`。

本地开发：

```bash
pip install -r requirements-dev.txt
VOLUME_DIR=/path/to/volumes uvicorn app.main:app --port 8000
pytest
```

## 分卷目录布局

- 直接布局：`$VOLUME_DIR/survey.z01, survey.z02, …, survey.zip`
- 单套子目录：`$VOLUME_DIR/<某子目录>/…`（根目录无分卷、只有一个子目录时自动进入）
- 多套并存：请求里带 `volume_subdir` 指定子目录名（仅允许单层路径分量）

## API

所有请求体为 JSON。`original_sizes` 是交接单上**按
`.z01 … .zNN, .zip` 顺序**排列的各卷原长。

### POST /api/plan — 续传测算 + 校验标记

请求：

```json
{
  "selected": ["scene_7.tif", "scene_9.tif"],
  "original_sizes": [1048576, 1048576, 873201],
  "verify": true,
  "volume_subdir": null
}
```

响应（200）：

```json
{
  "volumes": [
    {"volume": "survey.z01", "index": 0, "original_size": 1048576,
     "received_size": 1048576, "need": 0},
    {"volume": "survey.z02", "index": 1, "original_size": 1048576,
     "received_size": 600000, "need": 123400},
    {"volume": "survey.zip", "index": 2, "original_size": 873201,
     "received_size": 873201, "need": 0}
  ],
  "total_need": 123400,
  "selected": ["scene_7.tif", "scene_9.tif"],
  "images": [
    {
      "name": "scene_7.tif",
      "status": "verified",
      "verified": true,
      "total_need": 0,
      "needs": {},
      "minimum_resume": null,
      "failed_volumes": null,
      "error": null,
      "body": {
        "compression": "deflate",
        "crc32": "ac4b3914",
        "uncompressed_size": 20000,
        "global_offset": 114,
        "global_end": 5119
      }
    }
  ]
}
```

`volumes[].need` 已把所选各图在该卷上的需求**取最大值合并**：补齐该字节数后，
所有落在该卷的相关片段都可达。`total_need` 为各卷需求之和。

图片 `status`：

| status | 含义 |
|---|---|
| `verified` | 正文已收齐，Deflate 解码长度与 CRC32 全部通过，可下载 |
| `complete_unverified` | 字节已齐但本次 `verify=false`，未做校验（下载时仍强制校验） |
| `incomplete` | 本地头已能确定正文范围，但正文还有缺口；`needs` 给出每卷续传量 |
| `header_pending` | 本地头本身没收齐，**正文范围尚不确定**；`minimum_resume` 给出能继续核对的最少续传量 |
| `header_corrupt` | 头部签名/字段损坏，或压缩方式非 Deflate |
| `verify_failed` | 解码、长度或 CRC 失败；`failed_volumes` 列出正文涉及的卷 |
| `not_found` | 中央目录里没有该成员名 |

`header_pending` 时不臆测正文长度，只返回让 LFH 变得可读所需的最少字节
（例如固定 30 字节头还差 5 字节，就只要 5 字节，而不是整卷）。续传后再次
调用即可得到正文范围与完整需求。

### POST /api/download — 校验通过后下载原件

```json
{ "name": "scene_7.tif", "original_sizes": [1048576, 1048576, 873201] }
```

- 成功（200）：`Content-Type: image/tiff`，流式输出解压后的原始 TIFF，
  带 `Content-Length`、`Content-Disposition`、`X-CRC32`。
- 未收齐/头部不可用：409 `not_downloadable`。
- 校验失败：409，信息中列出涉及卷。
- 中央目录缺损：422 `central_directory_damaged`。

下载在响应前先做一遍流式校验，输出过程中分块解压；任何一步失败都不会
返回半成品。

### POST /api/members — 查看末卷中央目录成员清单

```json
{ "original_sizes": [1048576, 1048576, 873201] }
```

### GET /healthz

## 错误码

| HTTP | error | 触发条件 |
|---|---|---|
| 422 | `central_directory_damaged` | 末卷缺 EOCD/中央目录、目录截断或签名/长度不符、分卷数与原长不符 |
| 422 | `unsupported_format` | ZIP64 痕迹、32 位饱和字段 |
| 409 | `not_downloadable` | 下载目标未收齐、头部待定或校验失败 |
| 400 | `bad_request` | 入参非法、成员名含路径穿越等 |

## 设计要点

- `app/archive.py` 把“计划中的分卷拼接流”抽象成可寻址字节流，全局偏移通过
  前缀和映射回 `(卷, 卷内偏移)`，成员跨卷对上层透明。
- `first_gap` / `volume_need_for_range` 纯算术计算缺口，不读取正文即可算出
  每卷续传量；某卷在边界前截断时，即使下一卷已齐，也正确识别为缺口。
- 校验与下载使用 `zlib.decompressobj(-15)` 原始 Deflate 流，64 KiB 分块，
  只保留滚动 CRC32 与累计长度，不缓存整图。
- 文件描述符按需打开、请求结束（含异常与客户端断连）统一关闭。
