# OCI Image Unpacker

离线排查容器文件缺失时，从交付镜像还原最终根文件系统的服务。
上传仅含单个 manifest 的 OCI Image Layout tar，当次请求返回还原后的 `rootfs.tar`。

镜像发版前，还可以上传原版 `.deb` 做逐文件核验：哪个包文件与镜像不符、
从哪一层开始不符，当次请求返回 JSON 报告。

## 快速开始（docker compose）

```bash
docker compose up --build
```

服务监听 <http://localhost:8000>，打开 <http://localhost:8000/docs>：

1. 先调 `GET /sample-image` 下载样例镜像 `sample-image.tar`（Swagger 里点 "Download file"）；
2. 再在 `POST /unpack` 里上传该 tar，响应即为 `rootfs.tar`；
3. 再调 `GET /sample-deb` 下载样例包 `demo-pkg_1.0-1_amd64.deb`，与样例镜像
   一起提交给 `POST /verify-deb`，即可看到逐项核验与层归因报告。

命令行等价操作：

```bash
curl -OJ http://localhost:8000/sample-image          # 下载样例镜像
curl -OJ http://localhost:8000/sample-deb            # 下载样例 .deb
curl -F "file=@sample-image.tar" -OJ \
     http://localhost:8000/unpack                    # 得到 rootfs.tar
tar -tf rootfs.tar                                   # 查看还原结果
curl -F "image=@sample-image.tar" \
     -F "deb=@demo-pkg_1.0-1_amd64.deb" \
     http://localhost:8000/verify-deb                # 得到 JSON 核验报告
```

本地开发（不用 Docker）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
pytest                 # 运行测试
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/unpack` | 上传 OCI Image Layout tar（单 manifest），返回 `rootfs.tar`；任何校验/解包失败返回 400，不返回残缺文件系统 |
| `POST` | `/verify-deb` | 上传同一镜像 tar（字段 `image`）与原版 `.deb`（字段 `deb`），当次返回 JSON 核验报告；输入无效或处理失败只返回错误 |
| `GET` | `/sample-image` | 下载样例镜像（含删除、opaque、硬链接覆盖、dpkg 元数据） |
| `GET` | `/sample-deb` | 下载与样例镜像配套的样例包 `demo-pkg_1.0-1_amd64.deb` |
| `GET` | `/healthz` | 健康检查 |

## 校验与还原语义

- **完整性校验**：index.json 引用的 manifest blob、manifest 引用的 config 与
  各 layer blob 都会核对**存在性、字节大小、SHA-256**；每个 layer 解压后
  （gzip 层先解压）再与 config 中 `rootfs.diff_ids` 逐一核对。层数与
  diff_ids 数量不一致、摘要不符、缺块、损坏，整次请求报错。
- **层格式**：支持未压缩层（`...layer.v1.tar`）与 gzip 层
  （`...layer.v1.tar+gzip`，含 docker 对应 mediaType）。
- **按清单层序还原**：普通文件、目录、符号链接、硬链接与权限位（含
  setuid/sgid/sticky）；目录权限与 mtime 在全部层应用完后统一设置，避免
  只读目录阻断同层/上层写入。
- **whiteout / opaque**：每层先扫描全部条目，把 `.wh.<name>` 与
  `.wh..wh..opq` 的删除动作**只作用于下层文件系统**，然后再写入本层新
  内容。因此删除标记在层内的位置（文件前/后）不会影响同层新增文件。
- **硬链接覆盖安全**：新文件先写临时文件再 `rename` 替换，绝不原地截断，
  所以覆盖硬链接的一端时，另一端保留原字节。输出 tar 中仍共享 inode 的
  硬链接会以硬链接条目保留。
- **路径安全**：条目路径拒绝绝对路径与 `..`；符号链接目标（绝对目标按
  rootfs 内解释）与硬链接目标经解析后必须落在隔离目录内，写入前再随
  符号链接逐层解析校验，任何逃逸都会让整次请求失败。
- **请求隔离**：每个请求使用独立临时目录，失败即清理，成功响应发送后
  清理；请求之间互不影响。

## 包文件核验（POST /verify-deb）

`POST /verify-deb` 接收两个上传字段：`image`（单 manifest OCI Image
Layout tar）与 `deb`（原版 `.deb`）。镜像侧沿用与 `/unpack` 完全相同的
校验与叠层逻辑，随后：

- **dpkg 记录匹配**：`.deb` 控制信息中的包名、版本、架构必须与镜像
  `/var/lib/dpkg/status` 中已安装记录一致，否则整个请求报错（400）。
- **核对范围**：包内（data.tar）的普通文件，以及指向前序普通文件的硬
  链接（按目标文件内容核对）；目录、符号链接等其余条目不核对。支持
  gz / xz / bz2 / zstd / 未压缩的 control.tar 与 data.tar。
- **文件定位（按最终 diversions 表）**：读取镜像最终的
  `/var/lib/dpkg/diversions`：登记改道的包查**原路径**，其他包查**改道
  目标**；本地改道（属主为 `:`）适用所有包；无表或无对应条目时按原路径。
- **中间目录符号链接**：按镜像根解析（绝对目标不跳出 rootfs），最终
  分量本身不解引用。
- **分块比对**：逐项给出 `package_path`（包内路径）、`check_path`
  （镜像中实际检查的路径）与 `status`：`一致` / `缺失` / `非普通文件` /
  `字节不同`。
- **层归因**：对每个不一致项，沿最终定位的路径给出
  `diverged_layer`——最后一次一致之后首个偏离的层号（从 1 起）。判定
  以**层末状态**为准，whiteout 与 opaque 的实际删除计入；同层删除后
  原样补回（字节一致）不算偏离；从未一致过的文件标注
  `"diverged_layer": null, "note": "从未一致"`。归因在叠层过程中只记录
  实际变动，不逐层扫描整树、不重放层。
- **失败语义**：镜像无效、`.deb` 无效、dpkg 记录不匹配或处理失败时，
  只返回错误（400/500），不返回残缺报告。

响应示例（样例镜像 + 样例包）：

```json
{
  "package": "demo-pkg",
  "version": "1.0-1",
  "architecture": "amd64",
  "layer_count": 2,
  "summary": {"total": 6, "一致": 4, "缺失": 1, "非普通文件": 0, "字节不同": 1},
  "files": [
    {"package_path": "usr/bin/demo-tool", "check_path": "/usr/bin/demo-tool",
     "status": "字节不同", "diverged_layer": 2},
    {"package_path": "usr/share/demo-pkg/data.txt",
     "check_path": "/usr/share/demo-pkg/data.txt",
     "status": "缺失", "diverged_layer": 2},
    {"package_path": "usr/bin/demo-diverted",
     "check_path": "/usr/bin/demo-diverted.real", "status": "一致"}
  ]
}
```

## 样例镜像内容

两层（第一层 gzip，第二层未压缩），用于验证上述语义：

- 下层文件 `app/config.txt`、`app/data/remove.txt` 被 whiteout 删除；
- `secret/` 被标记 opaque：下层的 `secret/token.txt` 消失，同层新增的
  `secret/public.txt` 保留；
- `app/data/rebuilt.txt` 在同层先写新内容、后出现其 whiteout —— 新内容
  必须保留；
- `bin/tool` 与 `bin/tool-link` 在下层是同一硬链接，上层只覆盖
  `bin/tool`（`tool-v2`），`bin/tool-link` 必须仍是 `tool-v1`；
- 相对符号链接 `bin/tool-alias -> tool` 与绝对符号链接
  `etc/motd-link -> /etc/motd`；
- 权限位：`bin/tool` 0755、`secret/` 0700。

镜像还带有 dpkg 元数据与虚构的 `demo-pkg` 文件，配合样例 `.deb` 演示
`/verify-deb`：

- `usr/bin/demo-tool` 第一层与包内一致，第二层被改写（→ `字节不同`，
  第 2 层偏离）；
- `usr/share/demo-pkg/data.txt` 被第二层 whiteout 删除（→ `缺失`，
  第 2 层偏离）；
- `usr/bin/demo-ok` 第二层先删后原样补回（→ 仍 `一致`）；
- `usr/bin/demo-ok-hard` 在包与镜像中都是 `usr/bin/demo-ok` 的硬链接；
- `usr/bin/demo-diverted` 被本地改道至 `usr/bin/demo-diverted.real`；
- `lib/demo-lib.so.1` 经中间目录符号链接 `lib -> usr/lib` 定位到
  `/usr/lib/demo-lib.so.1`。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `UNPACK_WORKDIR` | `$TMPDIR/oci-unpacker` | 请求临时目录与样例镜像/样例包存放位置 |

