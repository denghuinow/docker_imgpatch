# 这个镜像自带 docker CLI（docker 命令）
FROM docker:27-cli

# 安装 python3 + xdelta3 + zstd
RUN apk add --no-cache python3 xdelta3 zstd ca-certificates

WORKDIR /app
COPY imgpatch.py /app/imgpatch.py
RUN chmod +x /app/imgpatch.py

ENTRYPOINT ["python3", "/app/imgpatch.py"]
