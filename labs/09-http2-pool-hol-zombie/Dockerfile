FROM golang:1.24-alpine AS build
WORKDIR /src
COPY go.mod main.go h2_config_go124.go h2_config_legacy.go ./
RUN go build -o /out/lab09 .

FROM alpine:3.21
COPY --from=build /out/lab09 /usr/local/bin/lab09
ENV MODE=all
ENTRYPOINT ["/usr/local/bin/lab09"]
