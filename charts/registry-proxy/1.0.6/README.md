# Registry Proxy

使用 Caddy 提供两个独立入口，Ingress 负责对外 HTTPS：

- `registry.example.com`：转发到自选 HTTPS 仓库。启用命名空间简写时，由 Caddy 转发并改写 GET 令牌请求。
- `docker.example.com`：公共镜像代理，采用提供的四个 gh-proxy 上游和路径改写规则。镜像层 GET 请求以 307 跳转到第一项上游，由 Docker 直连下载；`/v2`、`/v2/` 直接返回 200。

默认域名均为示例，部署前必须替换。两个入口使用不同域名，分别转发到 Caddy 8080 和 8081，避免公共 ping 响应影响上游仓库认证。仓库入口当前支持上游 HTTPS 443，`upstreamHost` 只填写域名。

`gh-proxy.org` 的 Docker Hub 路径使用 `/v2/docker/...`；直接把它作为 `daemon.json` 的 `registry-mirrors` 根地址时，Docker 请求的 `/v2/library/...` 路径不能正常拉取。本 Chart 保留现有路径改写，并只让镜像层下载跳转到改写后的地址。

若上游镜像是 `upstream.example.com/myteam/intelliconf:1.3.2`，设置 `upstreamHost=upstream.example.com` 和 `upstreamNamespace=myteam` 后，可用 `registry.example.com/intelliconf:1.3.2` 推拉。`auth.realmURL` 填写上游 `/v2/` 响应中 `WWW-Authenticate` 的 `realm` HTTPS 地址，必须包含路径且不带端口、查询参数或账号信息，例如 `https://dockerauth-cn-chengdu.aliyuncs.com/auth`。

## 1.0.6 副本数和跨节点调度

在 Rancher「应用 → Caddy 副本数」填写整数，最少 `1`，新安装默认 `2`。升级时 Rancher 可能保留原值 `1`，需要双副本时请改为 `2`。Helm 对应参数为 `--set replicaCount=2`。

副本数大于 `1` 时自动启用 Pod 软反亲和，优先将同一命名空间、同一安装实例的 Caddy Pod 调度到不同节点。节点不足时允许同节点运行。单副本不生成反亲和规则。升级后可用 `kubectl -n infra get pods -l app.kubernetes.io/instance=registry-proxy -o wide` 查看 `NODE` 列。

## 1.0.5 私有仓库上传超时

**升级前确认处理私有域名的控制器及版本。** [Traefik v3.8.0](https://github.com/traefik/traefik/releases/tag/v3.8.0) 起支持[按 Ingress 路由设置超时](https://doc.traefik.io/traefik/v3.8/reference/routing-configuration/kubernetes/ingress/)。旧版本不支持，解析注解失败时可能跳过整个 Ingress。版本过旧或无法确认时，先设置 `--set ingress.registryReadTimeoutSeconds=0` 并移除共享配置中的这类注解。Helm 无法从 Ingress Class 名称判断版本。

当 `ingress.enabled=true` 且 `ingress.className=traefik` 时，默认只给私有 Ingress 添加 `traefik.ingress.kubernetes.io/router.respondingtimeouts.readtimeout`，值为 `600s`。超时按单次请求计算，上传会话可以包含多个请求。公共入口、Caddy 和集群 EntryPoint 配置保持不变。其他类名（包括自定义名称和空值）不自动添加。较长的读取时间会让慢客户端占用连接更久。

```yaml
ingress:
  registryReadTimeoutSeconds: 600
  registryWriteTimeoutSeconds: 0
```

- `ingress.registryReadTimeoutSeconds` 默认为 `600`，填 `0` 关闭两条私有超时注解的自动生成。
- `ingress.registryWriteTimeoutSeconds` 默认为 `0`，Chart 省略写超时注解，继承 [EntryPoint](https://doc.traefik.io/traefik/v3.8/reference/install-configuration/entrypoints/) 的 `writeTimeout`。填正整数时，Chart 为私有路由添加 `traefik.ingress.kubernetes.io/router.respondingtimeouts.writetimeout`。
- [路由的有限写超时](https://doc.traefik.io/traefik/v3.8/reference/routing-configuration/http/routing/router/) 必须大于或等于读超时，否则路由可能被禁用。读写超时同时计时，请为上游处理和响应预留时间。Chart 无法校验继承值，部署前请核对入口配置。
- `ingress.annotations` 仍由两个入口共用。若其中已有上述任一读写注解，保留共享设置并跳过两条私有注解的自动生成，避免混用。要只调整私有入口，请从共享配置移除这两个键，使用专用秒数字段。

升级前用实际 values 运行 `helm template registry-proxy ./charts/registry-proxy/1.0.6 -n infra -f values.yaml`，核对两个 Ingress。复用旧值时可用 `--set ingress.registryReadTimeoutSeconds=600,ingress.registryWriteTimeoutSeconds=0` 显式应用两个默认值。部署后检查控制器已加载私有路由，使用未缓存的新层验证单次上传请求超过 60 秒后仍能完成并提交清单。若仍中断，按上传 UUID 和时间对照客户端、负载均衡、Traefik、Caddy 与上游日志。仅凭会话耗时、499 或 `blob upload invalid` 无法定位中断环节。

## 1.0.4 短路径鉴权

1.0.3 会把上游的完整仓库名留在短路径的认证挑战中。BuildKit 可能同时申请 `repository:intelliconf:pull,push` 和 `repository:myteam/intelliconf:pull`。GET 改写后两个范围指向同一仓库。若令牌服务只采用最后一项，上传新层会因缺少 `push` 而失败。构建日志中的申请范围不能证明实际授权，复用已有层也无法验证上传。

1.0.4 对单段仓库的 blobs、manifests、tags/list 和 referrers 请求补上命名空间，并在挑战中把该命名空间下的单段仓库名还原为短名。BuildKit 可按同一仓库合并动作。短路径挑战指向 `/_registry_auth/short-token`，对 POST 返回 `405 Allow: GET`，让支持回退的客户端重新发起 GET。代理不解析表单或把凭据放进 URL。GET 按项处理重复或空格分隔的 `scope`，只补短仓库名，保留原始动作、其他仓库和 `service`。代理不追加 `push`，也不替客户端合并任意重复授权。

从 1.0.3 升级无需新增参数或修改客户端镜像名。确认上游支持 GET 令牌请求，并允许访问新的认证路径。仅支持 OAuth POST 或无法回退 GET 的客户端请使用完整路径 `registry.example.com/myteam/intelliconf:1.3.2`。登录和完整路径使用原来的 `/_registry_auth/token`，保留 POST。多段仓库路径按完整路径转发，若以前依赖自动给 `group/image` 再加前缀，请显式使用 `myteam/group/image`。

## Helm 安装

编辑 `values.yaml`，或通过参数覆盖：

```bash
helm upgrade --install registry-proxy ./charts/registry-proxy/1.0.6 \
  --namespace infra --create-namespace \
  --set ingress.host=registry.example.com \
  --set upstreamHost=registry-upstream.example.com \
  --set publicProxy.host=docker.example.com
```

使用命名空间简写时，再传入 `--set upstreamNamespace=myteam` 和 `--set auth.realmURL=https://auth.example.com/auth`；实际认证地址以该仓库返回的 `realm` 为准。阿里云成都的当前示例值为 `upstreamNamespace=luokuiai`、`auth.realmURL=https://dockerauth-cn-chengdu.aliyuncs.com/auth`，仓库域名仍须填写自己的 ACR 公网地址。

自动签发使用已有的 `ClusterIssuer/letsencrypt`。将两个实际域名解析到 Ingress 入口；如果签发器使用 HTTP-01，公网 80 端口需要可达。签发成功后，cert-manager 创建同命名空间的 `registry-proxy-tls` 和 `registry-proxy-public-tls` Secret。
自动签发时，两个入口最终使用的 TLS Secret 名称必须不同；留空时分别使用上述默认名称。

证书配置沿用 Komodo 的 Ingress 注解和 TLS Secret 方式。两个入口共用 `ingress.annotations`，默认包含 `traefik.ingress.kubernetes.io/router.tls: "true"`，自动签发和使用已有证书时都会启用 HTTPS 路由。可在该配置中补充 Traefik 入口等注解；证书签发统一由 `ingress.clusterIssuer` 管理，手动设置的 `cert-manager.io/issuer`、`cert-manager.io/cluster-issuer` 和 `kubernetes.io/tls-acme` 注解会被清除或覆盖。

使用已有证书时，清空 `ingress.clusterIssuer` 并指定同命名空间的 TLS Secret。若已有证书同时覆盖两个入口域名，两个入口可以填写相同的 Secret 名称：

```bash
helm upgrade --install registry-proxy ./charts/registry-proxy/1.0.6 \
  --namespace infra --create-namespace \
  --set ingress.host=registry.example.com \
  --set upstreamHost=registry-upstream.example.com \
  --set publicProxy.host=docker.example.com \
  --set-string ingress.clusterIssuer= \
  --set ingress.tls.secretName=my-existing-tls \
  --set publicProxy.tls.secretName=my-existing-public-tls
```

## Rancher 安装

本 Chart 位于 Git 仓库的 `charts/registry-proxy/1.0.6/`，无需生成 `index.yaml` 或上传 `.tgz` 包。

在 Rancher 的“应用 → 仓库 → 创建”中选择 Git 仓库，填写本仓库的 Git 地址和实际分支。同步完成后，在“应用 → Charts”搜索 `registry-proxy`，选择 `1.0.6`，安装命名空间选 `infra`。已有安装可在“已安装的应用”中升级到 `1.0.6`，先在“应用”核对副本数，在“域名 / HTTPS”核对私有仓库读写超时。若填写了上游命名空间，同时补齐“上游令牌认证地址”，并确认升级页面 YAML 中的 `image.tag` 为字符串 `"2.11"`（Rancher 可能沿用旧版保存的镜像标签）。公共代理启用时，把拉取机器可以直连的 HTTPS 上游放在“公共镜像上游地址”第一项。

Chart 包含 `questions.yaml`，安装页面可填写私有仓库代理域名、公共镜像代理域名、上游仓库域名、上游命名空间、上游令牌认证地址、Ingress Class、ClusterIssuer、TLS Secret、副本数，以及是否启用公共镜像代理。“公共镜像上游地址”列表对应 `publicProxy.upstreams`，可直接在表单中添加、删除或修改；至少保留一个 HTTPS 地址，不带路径，且须兼容现有 gh-proxy 路径规则。第一项用于镜像层直连下载，其他请求按列表顺序选择上游。CPU/内存在 `resources` 配置。

公共入口默认启用 Traefik 限流：按 Traefik 看到的来源 IP，平均每秒 5 次请求、允许短时间连续通过 30 次请求；这 30 次是额度容量，不是额外的每秒速率，耗尽后按每秒 5 次恢复。在 Rancher 表单中可调整或关闭，突发额度设得过低可能影响镜像拉取。Chart 创建 `Middleware` 并仅挂到公共 Ingress；已有的 `ingress.annotations` 中间件引用会保留，私有仓库入口不使用这条限流。集群需要安装 Traefik `Middleware` CRD 并启用 Kubernetes CRD provider。若 Traefik 设置了 `safeNaming=true`，在表单中勾选“Traefik 已启用 safeNaming”。

表单参照 Komodo 按“应用”“代理配置”“域名 / HTTPS”分组。两个代理域名、Ingress Class 和证书设置集中在“域名 / HTTPS”，关闭 Ingress 时隐藏对应字段；关闭公共代理时隐藏其上游、域名和证书字段。Ingress Class 和 ClusterIssuer 都使用集群资源下拉框；TLS Secret 名称与 Komodo 一样保留文本输入，以支持自动签发时的新名称及已有证书名称。使用已有证书时清空 ClusterIssuer 选择。

仓库域名默认值为示例，部署前必须替换。两个代理域名必须不同。公共上游默认第一项是 `https://gh-proxy.org`，拉取机器须能直连该地址。

## 行为与验证

- Caddy 监听容器内 HTTP 8080（仓库入口）和 8081（公共入口），不自行申请证书，不需要持久卷。
- 配置变化会改变 Pod 模板的校验和，由 Deployment 滚动更新加载新配置。
- readiness 使用 TCP 探测。未登录访问 Registry `/v2/` 通常返回 401。
- 未设置上游命名空间时，仓库入口保留上游 `WWW-Authenticate` 认证挑战；设置后，Caddy 将挑战中的认证地址指向自身，再把 GET 令牌请求转发到上游，并改写短仓库 `scope`。原有 `service` 值保持不变。
- 默认 Caddy 镜像为 `caddy:2.11`。
- 仓库入口向上游发送不带 `:443` 的 `Host: upstreamHost`，并去掉 `X-Forwarded-For`、`X-Forwarded-Host`、`X-Forwarded-Proto`，使阿里云 ACR 等上游看到与直接拉取更一致的请求。上游日志将记录代理节点地址，而不是通过这些头获取原客户端地址。
- 仓库入口只改写指向上游仓库自身的绝对 `Location`，保留路径和查询参数；对象存储等其他域名的跳转保持原样。
- Docker 客户端仍需能访问上游返回的对象存储地址。阿里云 ACR 个人版应填写 `crpi-...personal.cr.aliyuncs.com` 公网入口；若镜像层仍跳转到 `oss-cn-chengdu-internal.aliyuncs.com`，不能直接无条件改写为公网域名，因为 OSS 签名可能绑定 `Host`。设置 `upstreamNamespace` 不会改变该下载地址。
- 私有入口的推拉权限由上游令牌服务和仓库决定。使用短路径时，客户端和上游都需要支持 GET 令牌请求。
- 公共入口将 `/v2/library/nginx/...` 和 `/v2/nginx/...` 改写为 `/v2/docker/nginx/...`。镜像层 GET 请求返回 307，Docker 直接从 `publicProxy.upstreams` 第一项下载，镜像层字节不经过本 Chart 的 Caddy；清单、HEAD 等请求仍走 Caddy，按列表顺序使用上游和被动健康检查。
- 公共入口限流约束进入该域名的请求，包括清单、HEAD 和镜像层跳转；307 后客户端直连上游的下载流量不受它控制。多个 Traefik 副本各自计数；多个拉取机器若共用一个公网出口 IP，也共用同一限额。
- 直连下载要求拉取机器能访问第一项上游的镜像层地址。该跳转不会使用 Caddy 的其他上游故障切换；对私有镜像或需要跨域传递认证头的上游不适用。当前默认上游对 `Range: bytes=0-0` 返回完整层文件，因此下载中断后可能从头重下，反复中断可能导致拉取失败。
- 公共入口不需要时设置 `publicProxy.enabled=false`，对应监听端口和 Ingress 会一起移除。

部署后使用实际域名检查：

```bash
kubectl -n infra get pods,ingress,certificate
curl -i https://registry.example.com/v2/
curl -i https://docker.example.com/v2/
docker login registry.example.com
docker pull registry.example.com/namespace/image:tag
docker pull docker.example.com/library/nginx:alpine
```

配置 `upstreamNamespace` 和 `auth.realmURL` 后，再用 `docker pull registry.example.com/image:tag` 检查省略命名空间的拉取。仓库入口未登录返回带认证挑战的 401 属于正常流程；公共入口 `/v2/` 应返回 200。证书就绪、登录成功、公共镜像拉取以及私有镜像拉取和推送均需在实际集群验证。

## 本地回归

在仓库根目录运行下列命令，二进制路径替换为本机绝对路径。需要 Helm、Caddy 2.11、Registry 2、OpenSSL、本机 Linux Docker Engine 和支持双架构构建的 Buildx。已在系统目录安装插件时可省略 `BUILDX_BIN`。不设置 `REGISTRY_BIN` 会跳过 Docker 推拉测试。

```bash
CADDY_BIN=/path/to/caddy REGISTRY_BIN=/path/to/registry BUILDX_BIN=/path/to/docker-buildx \
  uv run --with pyyaml python -B -m unittest discover -v -s tests/registry-proxy
```

测试只向 `127.0.0.1` 推拉，使用临时凭据和本地签名的令牌。模拟令牌服务对同一仓库只采用最后一项授权，覆盖上游接受 POST 和返回 405 两种情况。每次用 `FROM scratch` 加入随机内容，在 Registry 存储中检查新增层，并验证只读拉取和拒绝推送。该模拟不代表已核实某一云厂商的令牌签发策略。
