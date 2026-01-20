# 离线 Docker 镜像增量补丁工具设计文档（imgpatch）

## 1. 背景与问题

在实际生产/离线环境中，常见需求是：

* 目标机器无法访问镜像仓库（无网 / 内网隔离 / 无 registry）
* 不希望在目标机执行 `docker build`（缺少构建环境、耗时、不可控）
* 但仍希望在目标机完成镜像版本升级，例如：

  * `denghui/doc-parse-api:v1.0.5` → `denghui/doc-parse-api:v1.0.6`

传统方案为全量分发 `docker save` 导出的 tar 文件，但缺点是：

* tar 体积通常较大，分发成本高
* 多次升级重复传输大量相同内容

因此需要一个“离线镜像增量补丁系统”。

---

## 2. 目标

实现一个工具（imgpatch），支持以下流程：

> **在生成端：基于 v1.0.5 和 v1.0.6 创建补丁文件**
> **在目标端：仅依赖 v1.0.5 镜像 + 补丁文件，生成 v1.0.6 镜像**
> **过程中不允许 pull、不允许 build**

核心能力：

* ✅ patch 生成：`make old new -> patch_dir`
* ✅ patch 应用：`apply old patch_dir -> new image`
* ✅ 跨机器可用（补丁生成机 ≠ 补丁应用机）
* ✅ 仅依赖 Docker 环境，不依赖目标机安装构建工具链（依赖可以容器化）

---

## 3. 约束条件

### 3.1 必须满足

* 目标机无需访问 registry，不能依赖 `docker pull`
* 目标机不执行 `docker build`
* 目标机本地必须已有旧镜像 `old_ref`（如 `v1.0.5`）
* patch 文件需要可离线拷贝（scp/u盘/离线传输）

### 3.2 允许/可接受

* 允许使用 `docker save` / `docker load`
* 允许使用临时中间文件（tar/patch）存储在磁盘
* 允许通过容器运行工具（无需宿主安装依赖）

---

## 4. 技术方案

### 4.1 核心思路

采用“二进制差分补丁”实现：

* `docker save old` 导出旧镜像为 tar
* `docker save new` 导出新镜像为 tar
* 使用 `xdelta3` 生成 delta：

  * `old.tar + patch => new.tar`
* patch 再使用 `zstd` 压缩，形成离线补丁包

### 4.2 关键工程问题：docker save 的非确定性

在实际验证中发现：

* 两台机器上同一个镜像 `.Id` 与 `RootFS.Layers` 完全一致
* 但 `docker save` 生成的 tar 文件字节流不同（hash 不一致）
* 导致 `xdelta3` 补丁无法跨机器应用

原因：

* `docker save` 输出 tar 中 entry 顺序、header 元数据等并非完全确定性
* 在不同机器/不同 docker 版本/不同环境下可能变化

### 4.3 解决方案：Canonicalize docker save tar（确定性重打包）

在生成补丁与应用补丁阶段，引入“规范化 tar”的步骤：

1. 先 `docker save` 得到 `raw.tar`
2. 将 raw.tar 解开并重新打包为 `canon.tar`
3. 规范化规则：

   * tar entry 名称排序
   * mtime/uid/gid/uname/gname 固定
   * mode 统一（目录 755；文件 644 或保留可执行位）
   * 文件内容不修改，仅重写 tar header

最终差分对象不再是 raw.tar，而是 canon.tar，从而保证跨机器稳定。

---

## 5. 镜像一致性校验策略

补丁应用时必须确保“旧镜像内容一致”，否则补丁无意义。

采用校验维度：

* **RootFS.Layers 列表校验（强一致）**

  * `docker image inspect -f "{{json .RootFS.Layers}}" old_ref`
  * layer digest 列表必须与补丁 meta 中记录一致

> 注意：不依赖 RepoDigest（有些本地镜像可能没有 RepoDigest）。

---

## 6. 文件格式与产物

补丁输出为目录（`.patch`）：

```
doc-parse-api_v105_to_v106_canon.patch/
  ├── meta.json
  ├── patch.xdelta.zst
  ├── old_layers.json
  └── new_layers.json
```

### 6.1 meta.json 关键字段

* `format`: 补丁格式版本标识
* `old_image` / `new_image`: 生成补丁时的镜像引用
* `old_layers` / `new_layers`: RootFS layers
* `delta_uncompressed_sha256`: patch 解压后校验值
* `delta_zstd_sha256`: patch 压缩包校验值

---

## 7. 使用流程

### 7.1 生成补丁（生成端）

命令：

```bash
imgpatch.py make \
  --old denghui/doc-parse-api:v1.0.5 \
  --new denghui/doc-parse-api:v1.0.6 \
  --out doc-parse-api_v105_to_v106_canon.patch
```

将补丁目录打包传输：

```bash
tar -czf doc-parse-api_v105_to_v106_canon.patch.tgz doc-parse-api_v105_to_v106_canon.patch
```

### 7.2 应用补丁（目标端）

目标端必须已有旧镜像：

```bash
docker image inspect denghui/doc-parse-api:v1.0.5
```

应用补丁：

```bash
tar -xzf doc-parse-api_v105_to_v106_canon.patch.tgz

imgpatch.py apply \
  --old denghui/doc-parse-api:v1.0.5 \
  --patch doc-parse-api_v105_to_v106_canon.patch \
  --tag denghui/doc-parse-api:v1.0.6
```

---

## 8. 容器化运行（推荐方式）

为避免在目标机安装 `xdelta3 / zstd`，工具使用 Docker 容器运行：

### 8.1 Dockerfile

```Dockerfile
FROM docker:27-cli
RUN apk add --no-cache python3 xdelta3 zstd ca-certificates

WORKDIR /app
COPY imgpatch.py /app/imgpatch.py
RUN chmod +x /app/imgpatch.py

ENTRYPOINT ["python3", "/app/imgpatch.py"]
```

构建：

```bash
docker build --no-cache -t imgpatch-tool .
```

### 8.2 生成补丁（容器方式）

```bash
docker run --rm \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$(pwd)":/work \
  imgpatch-tool make \
    --old denghui/doc-parse-api:v1.0.5 \
    --new denghui/doc-parse-api:v1.0.6 \
    --out /work/doc-parse-api_v105_to_v106_canon.patch
```

### 8.3 应用补丁（容器方式）

```bash
docker run --rm \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v "$(pwd)":/work \
  imgpatch-tool apply \
    --old denghui/doc-parse-api:v1.0.5 \
    --patch /work/doc-parse-api_v105_to_v106_canon.patch \
    --tag denghui/doc-parse-api:v1.0.6
```

> `-v /var/run/docker.sock:/var/run/docker.sock` 是关键，它允许容器内 docker cli 操作宿主 docker daemon。

---

## 9. 验证与验收标准

升级完成后必须满足：

1. 目标机存在新镜像 tag：

   ```bash
   docker image inspect denghui/doc-parse-api:v1.0.6
   ```

2. 可验证 RootFS layers 与生成端一致：

   ```bash
   docker image inspect --format='{{range .RootFS.Layers}}{{println .}}{{end}}' denghui/doc-parse-api:v1.0.6
   ```

3. 服务可正常启动（由业务侧自行验证容器运行）

---

## 10. 风险与注意事项

* patch 依赖旧镜像内容一致（必须按 layer 校验）
* patch 生成与应用会占用磁盘空间（生成 raw.tar/canon.tar/new.tar）
* 非常大镜像可能导致 apply 时间较长
* patch 数据传输建议同时传输校验文件，确保离线传输不损坏

---

## 11. 结论

通过 “canonical tar + xdelta3 + zstd” 的组合，imgpatch 实现了：

* ✅ 离线镜像增量补丁
* ✅ 跨机器应用
* ✅ 不 pull、不 build
* ✅ 可容器化运行（目标机仅需 Docker）

该方案可作为隔离网络环境下 Docker 镜像升级的标准化交付模式。

