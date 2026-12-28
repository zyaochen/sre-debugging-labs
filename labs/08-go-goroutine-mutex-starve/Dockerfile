FROM golang:1.24-alpine AS build
WORKDIR /src
COPY go.mod main.go ./
RUN go build -o /out/lab08 .

FROM alpine:3.21
RUN apk add --no-cache curl
COPY --from=build /out/lab08 /usr/local/bin/lab08
EXPOSE 18088
ENV MODE=buggy
ENTRYPOINT ["/usr/local/bin/lab08", "-role=server", "-addr=0.0.0.0:18088"]
