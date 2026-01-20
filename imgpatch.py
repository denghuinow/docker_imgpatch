#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional


def run(cmd: List[str], cwd: Optional[str] = None, capture: bool = False) -> subprocess.CompletedProcess:
    """
    Run a command. If capture=True, returns stdout/stderr in the CompletedProcess (text mode).
    """
    try:
        if capture:
            return subprocess.run(
                cmd,
                cwd=cwd,
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        return subprocess.run(cmd, cwd=cwd, check=True)
    except subprocess.CalledProcessError as e:
        if capture:
            sys.stderr.write(e.stdout or "")
            sys.stderr.write(e.stderr or "")
        raise


def which_or_die(name: str) -> str:
    p = shutil.which(name)
    if not p:
        raise SystemExit(f"缺少依赖命令：{name}（请先安装）")
    return p


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk_size)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def docker_image_exists(ref: str) -> bool:
    try:
        run(["docker", "image", "inspect", ref], capture=True)
        return True
    except Exception:
        return False


def docker_save(image_ref: str, out_tar: Path) -> None:
    run(["docker", "save", image_ref, "-o", str(out_tar)])


def docker_load(in_tar: Path) -> str:
    cp = run(["docker", "load", "-i", str(in_tar)], capture=True)
    return (cp.stdout or "") + (cp.stderr or "")


def docker_tag(src_ref: str, dst_ref: str) -> None:
    run(["docker", "tag", src_ref, dst_ref])


def docker_list_loaded_refs(load_output: str) -> List[str]:
    """
    Parse docker load output for loaded image refs.
    Typical line: 'Loaded image: repo:tag'
    """
    refs = []
    for line in load_output.splitlines():
        line = line.strip()
        if line.lower().startswith("loaded image:"):
            refs.append(line.split(":", 1)[1].strip())
    return refs


def docker_layers(ref: str) -> List[str]:
    """
    Return RootFS layer digests list for the image.
    """
    cp = run(["docker", "image", "inspect", "-f", "{{json .RootFS.Layers}}", ref], capture=True)
    s = (cp.stdout or "").strip()
    return json.loads(s) if s else []


def xdelta_encode(old_tar: Path, new_tar: Path, out_delta: Path) -> None:
    run(["xdelta3", "-e", "-s", str(old_tar), str(new_tar), str(out_delta)])


def xdelta_decode(old_tar: Path, delta: Path, out_new_tar: Path) -> None:
    run(["xdelta3", "-d", "-s", str(old_tar), str(delta), str(out_new_tar)])


def zstd_compress(in_file: Path, out_file: Path, level: int = 19) -> None:
    run(["zstd", f"-{level}", "-T0", str(in_file), "-o", str(out_file)])


def zstd_decompress(in_file: Path, out_file: Path) -> None:
    run(["zstd", "-d", str(in_file), "-o", str(out_file)])


def write_json(path: Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def canonicalize_save_tar(in_tar: Path, out_tar: Path) -> None:
    """
    Canonicalize `docker save` tar to make it deterministic across machines:
      - Sort entries by name
      - Normalize tar header metadata (mtime/uid/gid/uname/gname/mode)
      - Preserve file contents exactly (no content rewrite)
    This avoids xdelta breaking due to non-deterministic tar ordering/metadata.
    """
    with tarfile.open(in_tar, "r") as tin:
        members = tin.getmembers()
        members.sort(key=lambda m: m.name)

        with tarfile.open(out_tar, "w") as tout:
            for m in members:
                f = tin.extractfile(m) if m.isfile() else None

                nm = tarfile.TarInfo(name=m.name)
                nm.type = m.type
                nm.linkname = m.linkname
                nm.size = m.size if m.isfile() else 0

                # Normalize metadata
                nm.mtime = 0
                nm.uid = 0
                nm.gid = 0
                nm.uname = ""
                nm.gname = ""

                if m.isdir():
                    nm.mode = 0o755
                elif m.isfile():
                    # keep executable bit if present
                    nm.mode = 0o755 if (m.mode & 0o100) else 0o644
                else:
                    nm.mode = 0o644

                if m.isfile():
                    tout.addfile(nm, fileobj=f)
                else:
                    tout.addfile(nm, fileobj=None)

                if f:
                    f.close()


def make_patch(old_ref: str, new_ref: str, out_patch: Path, keep_work: bool = False) -> None:
    which_or_die("docker")
    which_or_die("xdelta3")
    which_or_die("zstd")

    if not docker_image_exists(old_ref):
        raise SystemExit(f"本地不存在旧镜像：{old_ref}")
    if not docker_image_exists(new_ref):
        raise SystemExit(f"本地不存在新镜像：{new_ref}")

    out_patch = out_patch.resolve()
    out_patch.parent.mkdir(parents=True, exist_ok=True)

    workdir = Path(tempfile.mkdtemp(prefix="imgpatch-make-"))
    try:
        old_raw = workdir / "old.raw.tar"
        new_raw = workdir / "new.raw.tar"
        old_can = workdir / "old.canon.tar"
        new_can = workdir / "new.canon.tar"

        delta = workdir / "patch.xdelta"
        delta_zst = workdir / "patch.xdelta.zst"
        meta = workdir / "meta.json"

        print(f"[1/6] 导出旧镜像 tar（raw）: {old_ref}")
        docker_save(old_ref, old_raw)

        print(f"[2/6] 导出新镜像 tar（raw）: {new_ref}")
        docker_save(new_ref, new_raw)

        print("[3/6] 规范化 docker save 输出（canonical tar）")
        canonicalize_save_tar(old_raw, old_can)
        canonicalize_save_tar(new_raw, new_can)

        print("[4/6] 生成 xdelta 补丁（基于 canonical tar）")
        xdelta_encode(old_can, new_can, delta)

        print("[5/6] 压缩补丁（zstd）")
        zstd_compress(delta, delta_zst, level=19)

        print("[6/6] 写入元数据（用于校验与追溯）")
        meta_obj = {
            "format": "imgpatch-v2-canonical-save-tar",
            "created_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "old_image": old_ref,
            "new_image": new_ref,
            # Strong content identity checks
            "old_layers": docker_layers(old_ref),
            "new_layers": docker_layers(new_ref),
            # Checksums for patch integrity
            "delta_uncompressed_sha256": sha256_file(delta),
            "delta_zstd_sha256": sha256_file(delta_zst),
            # Helpful debugging info (not required for apply)
            "old_raw_tar_sha256": sha256_file(old_raw),
            "new_raw_tar_sha256": sha256_file(new_raw),
            "old_canon_tar_sha256": sha256_file(old_can),
            "new_canon_tar_sha256": sha256_file(new_can),
            "notes": (
                "Apply side will docker-save old_image to raw.tar, canonicalize to canon.tar, "
                "verify old_layers match, xdelta-decode to new.canon.tar, then docker load."
            ),
        }
        write_json(meta, meta_obj)

        # Output as directory (xxx.patch)
        if out_patch.suffix == ".patch":
            out_dir = out_patch
        else:
            out_dir = out_patch.with_suffix(".patch")

        if out_dir.exists():
            raise SystemExit(f"输出目录已存在：{out_dir}")

        out_dir.mkdir(parents=True, exist_ok=False)
        shutil.copy2(delta_zst, out_dir / "patch.xdelta.zst")
        shutil.copy2(meta, out_dir / "meta.json")

        # Optional: store layers as convenience
        (out_dir / "old_layers.json").write_text(json.dumps(meta_obj["old_layers"], indent=2) + "\n", encoding="utf-8")
        (out_dir / "new_layers.json").write_text(json.dumps(meta_obj["new_layers"], indent=2) + "\n", encoding="utf-8")

        print(f"完成：{out_dir}")
        print("  - patch.xdelta.zst")
        print("  - meta.json")
        print("  - old_layers.json / new_layers.json")
    finally:
        if keep_work:
            print(f"保留临时目录：{workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


def apply_patch(old_ref: str, patch_dir: Path, target_ref: Optional[str], keep_work: bool = False) -> None:
    which_or_die("docker")
    which_or_die("xdelta3")
    which_or_die("zstd")

    if not docker_image_exists(old_ref):
        raise SystemExit(f"本地不存在旧镜像：{old_ref}")

    patch_dir = patch_dir.resolve()
    meta_path = patch_dir / "meta.json"
    delta_zst_path = patch_dir / "patch.xdelta.zst"
    if not meta_path.exists() or not delta_zst_path.exists():
        raise SystemExit(f"补丁目录不完整：需要 meta.json 与 patch.xdelta.zst（当前：{patch_dir}）")

    meta = read_json(meta_path)
    fmt = meta.get("format", "")
    if fmt not in ("imgpatch-v2-canonical-save-tar", "imgpatch-v1"):
        raise SystemExit(f"不支持的补丁格式：{fmt}")

    expected_old_layers = meta.get("old_layers") or []
    suggested_new_ref = meta.get("new_image")

    target_ref = target_ref or suggested_new_ref

    # Pre-check: old image content identity by layers
    if expected_old_layers:
        got_old_layers = docker_layers(old_ref)
        if got_old_layers != expected_old_layers:
            raise SystemExit(
                "旧镜像内容与补丁不匹配（RootFS.Layers 不一致）。\n"
                "说明你本机的 old_ref 不是生成补丁时使用的那份镜像内容。\n"
                f"  期望层数：{len(expected_old_layers)}，实际层数：{len(got_old_layers)}"
            )

    workdir = Path(tempfile.mkdtemp(prefix="imgpatch-apply-"))
    try:
        old_raw = workdir / "old.raw.tar"
        old_can = workdir / "old.canon.tar"
        delta = workdir / "patch.xdelta"
        new_can = workdir / "new.canon.tar"

        print(f"[1/6] 导出本地旧镜像 tar（raw）: {old_ref}")
        docker_save(old_ref, old_raw)

        print("[2/6] 规范化 docker save 输出（canonical tar）")
        canonicalize_save_tar(old_raw, old_can)

        print("[3/6] 解压补丁（zstd -> xdelta）")
        zstd_decompress(delta_zst_path, delta)

        expected_delta_sha = meta.get("delta_uncompressed_sha256")
        if expected_delta_sha:
            got_delta_sha = sha256_file(delta)
            if got_delta_sha != expected_delta_sha:
                raise SystemExit(
                    "补丁文件损坏（xdelta sha256 不一致）。\n"
                    f"  期望：{expected_delta_sha}\n"
                    f"  实际：{got_delta_sha}"
                )

        print("[4/6] 应用补丁（canonical old -> canonical new）")
        xdelta_decode(old_can, delta, new_can)

        print("[5/6] docker load 导入新镜像（从 canonical tar）")
        load_out = docker_load(new_can)
        loaded_refs = docker_list_loaded_refs(load_out)

        # Determine a reasonable src_ref for tagging
        src_ref = loaded_refs[-1] if loaded_refs else suggested_new_ref

        if src_ref and target_ref and src_ref != target_ref:
            print(f"[6/6] 给加载出的镜像打 tag：{src_ref} -> {target_ref}")
            docker_tag(src_ref, target_ref)
        else:
            print("[6/6] 跳过打 tag（docker load 已带目标 tag 或无法解析 Loaded image 行）")

        if target_ref and docker_image_exists(target_ref):
            print(f"完成：已生成镜像 {target_ref}")
        else:
            print("完成：已 docker load，但无法确认最终 tag（请检查 docker images 输出）。")
    finally:
        if keep_work:
            print(f"保留临时目录：{workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(
        prog="imgpatch",
        description="离线 Docker 镜像补丁工具：canonicalize(docker save) + xdelta + zstd，实现 old镜像 + 补丁 => new镜像（不 pull、不 build）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_make = sub.add_parser("make", help="生成补丁（需要本机同时有 old/new 镜像）")
    p_make.add_argument("--old", required=True, help="旧镜像引用，例如 denghui/doc-parse-api:v1.0.5")
    p_make.add_argument("--new", required=True, help="新镜像引用，例如 denghui/doc-parse-api:v1.0.6")
    p_make.add_argument("--out", required=True, help="输出补丁目录名（建议 xxx.patch）")
    p_make.add_argument("--keep-work", action="store_true", help="保留临时工作目录（调试用）")

    p_apply = sub.add_parser("apply", help="应用补丁（需要本机有 old 镜像）")
    p_apply.add_argument("--old", required=True, help="本地旧镜像引用（用于导出 old.tar）")
    p_apply.add_argument("--patch", required=True, help="补丁目录（包含 meta.json 与 patch.xdelta.zst）")
    p_apply.add_argument("--tag", required=False, help="应用后希望得到的镜像 tag（默认使用补丁 meta.json 里的 new_image）")
    p_apply.add_argument("--keep-work", action="store_true", help="保留临时工作目录（调试用）")

    args = parser.parse_args()

    if args.cmd == "make":
        make_patch(args.old, args.new, Path(args.out), keep_work=args.keep_work)
    elif args.cmd == "apply":
        apply_patch(args.old, Path(args.patch), args.tag, keep_work=args.keep_work)
    else:
        raise SystemExit("未知命令")


if __name__ == "__main__":
    main()
