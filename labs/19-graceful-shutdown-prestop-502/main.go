// Lab 19: Kubernetes Rolling Update / preStop async Endpoints race causing 502/ECONNRESET.
// Zero third-party dependencies: runs a real L7 reverse proxy and real HTTP backend servers,
// reproducing the async kube-proxy / Ingress endpoint removal lag during pod termination.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"sync"
	"sync/atomic"
	"time"
)

type backend struct {
	name      string
	addr      string
	ln        net.Listener
	srv       *http.Server
	ready     atomic.Bool
	inFlight  atomic.Int64
	served    atomic.Int64
}

func startBackend(name string, workDelay time.Duration) (*backend, error) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	b := &backend{name: name, addr: ln.Addr().String(), ln: ln}
	b.ready.Store(true)

	mux := http.NewServeMux()
	mux.HandleFunc("/work", func(w http.ResponseWriter, r *http.Request) {
		b.inFlight.Add(1)
		defer b.inFlight.Add(-1)
		select {
		case <-time.After(workDelay):
		case <-r.Context().Done():
			return
		}
		b.served.Add(1)
		w.WriteHeader(http.StatusOK)
		_, _ = fmt.Fprintf(w, "ok from %s\n", b.name)
	})
	mux.HandleFunc("/readyz", func(w http.ResponseWriter, _ *http.Request) {
		if !b.ready.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusOK)
	})

	b.srv = &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: 2 * time.Second,
	}
	go func() {
		_ = b.srv.Serve(ln)
	}()
	return b, nil
}

// terminate simulates pod deletion:
//   - buggy: kills listener & active connections immediately (no preStop, no Shutdown drain)
//   - fixed: flips /readyz=503, waits preStop > endpointSyncLag, then gracefully drains active requests
func (b *backend) terminate(graceful bool, preStopDelay time.Duration) {
	b.ready.Store(false)
	if !graceful {
		_ = b.srv.Close()
		return
	}
	time.Sleep(preStopDelay)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_ = b.srv.Shutdown(ctx)
}

type lbProxy struct {
	mu       sync.RWMutex
	targets  []*url.URL
	rr       atomic.Uint64
	bad502   atomic.Int64
	srv      *http.Server
	addr     string
}

func startProxy(initialAddrs []string) (*lbProxy, error) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	p := &lbProxy{addr: ln.Addr().String()}
	p.setTargets(initialAddrs)

	tr := &http.Transport{
		DisableKeepAlives:     true, // isolate per-request routing to expose race cleanly
		DialContext:           (&net.Dialer{Timeout: 300 * time.Millisecond}).DialContext,
		ResponseHeaderTimeout: 2 * time.Second,
	}

	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p.mu.RLock()
		ts := p.targets
		p.mu.RUnlock()
		if len(ts) == 0 {
			p.bad502.Add(1)
			http.Error(w, "no backends", http.StatusBadGateway)
			return
		}
		target := ts[int(p.rr.Add(1)-1)%len(ts)]
		rp := httputil.NewSingleHostReverseProxy(target)
		rp.Transport = tr
		rp.ErrorHandler = func(rw http.ResponseWriter, _ *http.Request, _ error) {
			p.bad502.Add(1)
			http.Error(rw, "upstream failed", http.StatusBadGateway)
		}
		rp.ServeHTTP(w, r)
	})

	p.srv = &http.Server{Handler: handler, ReadHeaderTimeout: 2 * time.Second}
	go func() { _ = p.srv.Serve(ln) }()
	return p, nil
}

func (p *lbProxy) setTargets(addrs []string) {
	urls := make([]*url.URL, 0, len(addrs))
	for _, a := range addrs {
		u, _ := url.Parse("http://" + a)
		urls = append(urls, u)
	}
	p.mu.Lock()
	p.targets = urls
	p.mu.Unlock()
}

func (p *lbProxy) close() {
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	_ = p.srv.Shutdown(ctx)
}

type result struct {
	Mode              string  `json:"mode"`
	TotalRequests     int64   `json:"total_requests"`
	OK200             int64   `json:"ok_200"`
	BadGateway502     int64   `json:"bad_gateway_502"`
	ClientErrors      int64   `json:"client_errors"`
	ErrorRatePct      float64 `json:"error_rate_pct"`
	EndpointSyncLagMs int64   `json:"endpoint_sync_lag_ms"`
	PreStopDelayMs    int64   `json:"prestop_delay_ms"`
}

func main() {
	mode := flag.String("mode", "buggy", "buggy (immediate SIGTERM exit) or fixed (preStop + Shutdown drain)")
	flag.Parse()

	graceful := *mode == "fixed"
	endpointSyncLag := 300 * time.Millisecond
	preStopDelay := 450 * time.Millisecond
	if !graceful {
		preStopDelay = 0
	}

	b1, err := startBackend("pod-old", 40*time.Millisecond)
	if err != nil {
		fmt.Fprintf(os.Stderr, "start b1: %v\n", err)
		os.Exit(1)
	}
	b2, err := startBackend("pod-keep", 40*time.Millisecond)
	if err != nil {
		fmt.Fprintf(os.Stderr, "start b2: %v\n", err)
		os.Exit(1)
	}
	defer b2.terminate(true, 0)

	proxy, err := startProxy([]string{b1.addr, b2.addr})
	if err != nil {
		fmt.Fprintf(os.Stderr, "start proxy: %v\n", err)
		os.Exit(1)
	}
	defer proxy.close()

	var (
		total  atomic.Int64
		ok200  atomic.Int64
		e502   atomic.Int64
		cliErr atomic.Int64
		stop   = make(chan struct{})
		wg     sync.WaitGroup
	)

	client := &http.Client{
		Timeout: 2 * time.Second,
		Transport: &http.Transport{
			MaxIdleConnsPerHost: 32,
		},
	}

	// Drive steady traffic through the proxy across the rolling update window.
	for i := 0; i < 16; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				select {
				case <-stop:
					return
				default:
				}
				total.Add(1)
				resp, err := client.Get("http://" + proxy.addr + "/work")
				if err != nil {
					if !errors.Is(err, context.Canceled) {
						cliErr.Add(1)
					}
					continue
				}
				_, _ = io.Copy(io.Discard, resp.Body)
				resp.Body.Close()
				if resp.StatusCode == http.StatusOK {
					ok200.Add(1)
				} else if resp.StatusCode == http.StatusBadGateway {
					e502.Add(1)
				} else {
					cliErr.Add(1)
				}
			}
		}()
	}

	// Warm up for 250ms, then trigger rolling deletion of pod-old.
	time.Sleep(250 * time.Millisecond)

	// Start replacement pod-new and add it to proxy after async endpoint propagation.
	b3, err := startBackend("pod-new", 40*time.Millisecond)
	if err != nil {
		fmt.Fprintf(os.Stderr, "start b3: %v\n", err)
		os.Exit(1)
	}
	defer b3.terminate(true, 0)

	// Kubernetes executes pod termination and EndpointSlice/kube-proxy removal IN PARALLEL:
	// the proxy still routes to pod-old for `endpointSyncLag` (300ms).
	var termWG sync.WaitGroup
	termWG.Add(2)
	go func() {
		defer termWG.Done()
		b1.terminate(graceful, preStopDelay)
	}()
	go func() {
		defer termWG.Done()
		time.Sleep(endpointSyncLag)
		proxy.setTargets([]string{b2.addr, b3.addr})
	}()
	termWG.Wait()

	// Continue traffic briefly after cutover to verify steady state.
	time.Sleep(250 * time.Millisecond)
	close(stop)
	wg.Wait()

	tot := total.Load()
	bad := e502.Load() + cliErr.Load()
	errPct := 0.0
	if tot > 0 {
		errPct = float64(bad) * 100.0 / float64(tot)
	}
	out := result{
		Mode:              *mode,
		TotalRequests:     tot,
		OK200:             ok200.Load(),
		BadGateway502:     e502.Load(),
		ClientErrors:      cliErr.Load(),
		ErrorRatePct:      errPct,
		EndpointSyncLagMs: endpointSyncLag.Milliseconds(),
		PreStopDelayMs:    preStopDelay.Milliseconds(),
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(out)
}
