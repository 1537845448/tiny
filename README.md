# SmartFix -> FastGPT 文件中转服务

这是附件中 FastAPI 服务的 Docker 部署版本，提供：

- `POST /sync-tickets`：下载 SmartFix 工单 ZIP，并逐个上传 PDF。
- `POST /proxy-file`：下载 SmartFix 附件，按元数据路由到 FastGPT 知识库。
- `POST /route-file`：只预览路由结果，不执行下载或上传。
- `GET /health`：容器存活检查。

## 启动

需要 Docker Engine 24+ 和 Docker Compose v2。

```bash
docker compose up -d --build
```

SmartFix/FastGPT 凭据已经写入 `docker-compose.yml`，不需要准备 `.env`。服务默认只绑定到本机 `127.0.0.1:18080`，检查服务：

```bash
curl http://127.0.0.1:18080/health
docker compose ps
docker compose logs -f smartfix-fastgpt
```

本工作机的 `8080` 已被其他服务占用，因此使用 `18080`；换到空闲主机时可在 `docker-compose.yml` 中改回 `8080`。

如果需要从其他机器访问，把 `docker-compose.yml` 端口映射中的 `127.0.0.1` 改成 `0.0.0.0`（或服务器内网地址）；生产环境建议在前面放 Nginx/Caddy，并在防火墙中只放行必要来源。

## 路由预览

显式指定 `datasetId` 时不会访问外部路由索引，适合先做连通性检查：

```bash
curl -X POST http://127.0.0.1:18080/route-file \
  -H 'content-type: application/json' \
  -d '{"fileName":"高校行业-历史维修工单.pdf","datasetId":"6a66d0ea93539733a5f6fa0b"}'
```

省略 `datasetId` 时，服务会调用 `FASTGPT_ROUTER_DATASET_ID` 对元数据做 RAG 路由；低置信度文件会进入待分类知识库 `FASTGPT_DATASET_ID`。

## 运维

```bash
docker compose restart
docker compose pull                  # 仅当改为使用远程镜像时需要
docker compose down
docker image ls smartfix-fastgpt-middleware
```

镜像以非 root 用户运行，根文件系统只读，`/tmp` 使用临时文件系统。凭据由 `docker-compose.yml` 注入，不会写入镜像层。

当前接口本身没有额外的调用方鉴权，公网部署时不要直接裸露端口，至少使用反向代理鉴权或网络层白名单。
