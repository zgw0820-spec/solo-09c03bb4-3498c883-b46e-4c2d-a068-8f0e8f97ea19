# 分卷 ZIP 续传测算、卷序核对与 TIFF 校验下载服务

外业站把测绘图打成 **32 位分卷 ZIP**（`.z01 … .zNN` + 末卷 `.zip`），断线后
每卷只能从已收到的字节后续传。档案员只急用其中几张 TIFF。本服务读取**只读
挂载**的已收分卷，回答三类问题：

1. 选定的每张图，**每个卷最少还要收多少字节**才能拿到它；
2. 图收齐后，**Deflate 解码长度与 CRC32 均通过**才允许下载原件；
3. 分卷曾按到件顺序改名、只剩末卷可辨认时，**核对 2～5 个待辨认卷的真实
   卷序**，仅在唯一排法通过整档校验时给出更名建议。

成员正文一律以固定大小分块流式处理，**峰值内存不随图片/卷大小增长**（实测
256 KiB 与 8 MiB 图片的 Python 峰值内存完全相同，约 320～380 KiB）。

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

### POST /api/volume-order/verify — 卷序核对与更名建议

测绘备份曾按到件顺序改名，现在只有末卷（含中央目录的 `.zip`）还能认出来，
档案员不敢把其余文件直接改回 `.z01/.z02`。本接口把**末卷固定在最后**，对
**2～5 个待辨认卷做全排列**（最多 `5! = 120` 种），逐排法做整档校验，全程
**只读、绝不改名或写入源文件**。

请求（`original_sizes` 仍是交接单按原顺序 `.z01 … .zNN, .zip` 登记的卷长，
条数必须等于“末卷 + 待辨认卷”总数）：

```json
{
  "last_volume": "survey.zip",
  "unknown_volumes": ["recv_03.bin", "recv_01.bin", "recv_02.bin"],
  "original_sizes": [1048576, 1048576, 1048576, 873201],
  "volume_subdir": null
}
```

每个候选排法都必须同时满足：

1. **用齐各卷并对上卷长**：每个位置上卷的实际字节数等于交接单对应登记长度；
2. **中央目录 ↔ 本地头一致**：末卷 EOCD/中央目录完好，其指向的每个本地文件
   头的成员名、压缩方式、压缩/原始大小、CRC 都与中央目录对得上；
3. **正文完整可校验**：每个成员的 Deflate 正文都完整解码，解码长度与
   CRC32 全部吻合（仅支持 32 位 Deflate，拒绝加密与 ZIP64）。

真实分卷的续盘若以成员正文续段开头，盘首会带 4 字节跨盘标记
`PK\x07\x08`（APPNOTE 8.5.5）；服务按“中央目录偏移为物理盘首偏移、顺序读
时跳过并校验标记”的约定处理；没有标记的续盘则从盘首 0 继续。

三种结论（HTTP 均为 200，结论在 `result` 字段）：

**唯一解 `unique`** — 仅一种排法通过全部校验，给出可执行的更名建议：

```json
{
  "result": "unique",
  "message": "仅有一种排法通过全部校验，可按建议更名",
  "candidates_checked": 6,
  "valid_order_count": 1,
  "unique_order": ["recv_03.bin", "recv_02.bin", "recv_01.bin", "survey.zip"],
  "rename_suggestion": [
    {"position": 1, "current_name": "recv_03.bin",
     "target_name": "survey.z01", "rename_required": true},
    {"position": 4, "current_name": "survey.zip",
     "target_name": "survey.zip", "rename_required": false}
  ],
  "members_verified": 4
}
```

**多解 `ambiguous`** — 有多种排法通过校验（例如存在两个字节相同、卷长相同
的卷）。只列前两种可行顺序，**不返回任何更名推荐**：

```json
{
  "result": "ambiguous",
  "valid_order_count": 2,
  "valid_orders": [["a.bin", "b.bin", "c.zip"], ["b.bin", "a.bin", "c.zip"]]
}
```

**无解 `no_solution`** — 没有任何排法通过。`failure_summary` 汇总各类原因及
出现次数，`failed_orders` 给出每个排法的具体原因与涉及卷（卷长不符、本地头
签名/成员名/大小对不上、Deflate 解码失败、长度或 CRC 不符等）。

末卷 EOCD/中央目录本身损坏，或出现 ZIP64 痕迹时，不进入排列、直接 422
（`central_directory_damaged` / `unsupported_format`）并说明原因。

### GET /healthz

## 错误码

| HTTP | error | 触发条件 |
|---|---|---|
| 422 | `central_directory_damaged` | 末卷缺 EOCD/中央目录、目录截断或签名/长度不符、分卷数与原长不符；卷序核对时同样适用 |
| 422 | `unsupported_format` | ZIP64 痕迹、32 位饱和字段、加密或非 Deflate 成员 |
| 409 | `not_downloadable` | 下载目标未收齐、头部待定或校验失败 |
| 400 | `bad_request` | 入参非法、成员名/文件名含路径穿越、待辨认卷不在 2~5 个、卷长条数不符、卷文件缺失等 |

## 设计要点

- `app/archive.py` 把“计划中的分卷拼接流”抽象成可寻址字节流，全局偏移通过
  前缀和映射回 `(卷, 卷内偏移)`，成员跨卷对上层透明。
- `first_gap` / `volume_need_for_range` 纯算术计算缺口，不读取正文即可算出
  每卷续传量；某卷在边界前截断时，即使下一卷已齐，也正确识别为缺口。
- 校验与下载使用 `zlib.decompressobj(-15)` 原始 Deflate 流，64 KiB 分块，
  只保留滚动 CRC32 与累计长度，不缓存整图。
- 文件描述符按需打开、请求结束（含异常与客户端断连）统一关闭。
- 卷序核对（`app/reorder.py`）只把末卷的中央目录解析一次，再对待辨认卷做
  全排列；每个候选排法先过卷长算术约束，再做本地头一致性与逐成员流式校验，
  失败即短路，最多 120 个候选。
- 跨盘读取按物理盘首寻址，进入续盘时按需校验并跳过 `PK\x07\x08` 标记，
  本地头跨卷边界也可正确读出；全程 `O_RDONLY`，有测试保证卷文件大小与
  mtime 在核对前后不变。
