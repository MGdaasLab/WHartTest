# WHartTest 执行节点（wharttest-node）镜像：Node 侧是零依赖静态单文件，镜像只需一个带 shell 的
# 最小运行时（节点在本机执行 Agent 下发的命令与文件操作）。
#
# 构建参数都有默认值，不传即上游官方镜像与官方源；内网 / CI 访问不了 Docker Hub 时换成 Harbor 上的
# 转存镜像，与根目录 Dockerfile 的 NODE_IMAGE / PYTHON_IMAGE 同一约定：
#   docker build -t registry.example.com/wharttest-node:<tag> apps/node
ARG GO_IMAGE=golang:1.22-alpine
ARG RUNTIME_IMAGE=alpine:3.20
ARG GOPROXY=https://goproxy.cn,direct

FROM ${GO_IMAGE} AS build
ARG GOPROXY
ARG TARGETARCH
ARG GOARCH
ENV GOPROXY=${GOPROXY}
WORKDIR /src

# 依赖单独一层，改代码不重下模块。
COPY go.mod go.sum ./
RUN go mod download

COPY . .

# 版本信息与 apps/node/Makefile 的 LDFLAGS 一致；由构建命令传入（git 短 SHA / 提交时间）。
# 优先使用显式传入的 GOARCH，未传时自动跟随 BuildKit 的 TARGETARCH（默认回退 amd64），兼顾单机构建与多架构 Buildx。
ARG VERSION=0.1.0
ARG COMMIT=unknown
ARG BUILD_TIME=unknown
RUN TARGET_GOARCH="${GOARCH:-${TARGETARCH:-amd64}}" && \
    CGO_ENABLED=0 GOOS=linux GOARCH="${TARGET_GOARCH}" go build -trimpath \
      -ldflags "-s -w \
        -X github.com/MGdaasLab/WHartTest/apps/node/internal/version.Version=${VERSION} \
        -X github.com/MGdaasLab/WHartTest/apps/node/internal/version.Commit=${COMMIT} \
        -X github.com/MGdaasLab/WHartTest/apps/node/internal/version.BuildTime=${BUILD_TIME}" \
      -o /out/wharttest-node ./cmd/wharttest-node

FROM ${RUNTIME_IMAGE}

# bash / curl / git / jq 是 Agent 在节点上执行任务时最常用的基础工具；节点本身只依赖静态二进制。
RUN apk add --no-cache bash ca-certificates curl git jq \
 && mkdir -p /opt/wharttest-workspace

COPY --from=build /out/wharttest-node /usr/local/bin/wharttest-node

# 构建期自检：二进制必须能直接在运行时基础镜像里执行。基础镜像与 GOARCH 不一致时
# （例如在 arm64 构建机上构建又没加 --platform linux/amd64）这里以 exec format error
# 直接失败，不会产出一个推到集群才崩的镜像。
RUN /usr/local/bin/wharttest-node version

# 默认连集群内控制面；节点凭据走环境变量 WHARTTEST_NODE_TOKEN（Secret 注入），不落镜像。
ENTRYPOINT ["/usr/local/bin/wharttest-node"]
CMD ["run", "--server", "http://wharttest-server:8080", "--config", "/etc/wharttest-node/node-policy.yaml"]
