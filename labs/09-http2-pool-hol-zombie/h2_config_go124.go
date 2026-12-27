//go:build go1.24

package main

import (
	"net/http"
	"time"
)

func configureFixedHTTP2(tr *http.Transport) {
	tr.HTTP2 = &http.HTTP2Config{
		SendPingTimeout:  120 * time.Millisecond,
		PingTimeout:      120 * time.Millisecond,
		WriteByteTimeout: 250 * time.Millisecond,
	}
}
