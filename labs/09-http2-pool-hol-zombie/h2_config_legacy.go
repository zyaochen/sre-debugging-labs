//go:build !go1.24

package main

import "net/http"

func configureFixedHTTP2(_ *http.Transport) {
	// Pre-Go 1.24 fallback relies on ResponseHeaderTimeout + transport eviction in main.go.
}
