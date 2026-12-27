package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/http"
	"os"
	"sort"
	"sync"
	"sync/atomic"
	"time"
)

// generateSelfSignedCert creates an in-memory TLS cert for 127.0.0.1 with zero external files.
func generateSelfSignedCert() (tls.Certificate, *x509.CertPool, error) {
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		Subject:      pkix.Name{CommonName: "lab09-h2-backend"},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(24 * time.Hour),
		KeyUsage:     x509.KeyUsageKeyEncipherment | x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
		DNSNames:     []string{"localhost"},
		IsCA:         true,
		BasicConstraintsValid: true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &priv.PublicKey, priv)
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	cert := tls.Certificate{
		Certificate: [][]byte{der},
		PrivateKey:  priv,
	}
	parsed, err := x509.ParseCertificate(der)
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	pool := x509.NewCertPool()
	pool.AddCert(parsed)
	return cert, pool, nil
}

// faultRelay forwards TCP connections to the healthy HTTP/2 backend, while allowing
// a specific existing connection ID to be silently blackholed (no FIN, no RST) to
// reproduce a half-open / LB-dropped zombie HTTP/2 connection.
type faultRelay struct {
	ln          net.Listener
	backendAddr string
	nextID      atomic.Int64
	mu          sync.Mutex
	blackholed  map[int64]chan struct{}
	closed      chan struct{}
	conns       []net.Conn
}

func startFaultRelay(backendAddr string) (*faultRelay, error) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	r := &faultRelay{
		ln:          ln,
		backendAddr: backendAddr,
		blackholed:  make(map[int64]chan struct{}),
		closed:      make(chan struct{}),
	}
	go r.acceptLoop()
	return r, nil
}

func (r *faultRelay) addr() string {
	return r.ln.Addr().String()
}

func (r *faultRelay) blackholeConn(id int64) {
	r.mu.Lock()
	if _, ok := r.blackholed[id]; !ok {
		r.blackholed[id] = make(chan struct{})
	}
	r.mu.Unlock()
}

func (r *faultRelay) isBlackholed(id int64) (chan struct{}, bool) {
	r.mu.Lock()
	ch, ok := r.blackholed[id]
	r.mu.Unlock()
	return ch, ok
}

func (r *faultRelay) close() {
	close(r.closed)
	_ = r.ln.Close()
	r.mu.Lock()
	for _, c := range r.conns {
		_ = c.Close()
	}
	r.mu.Unlock()
}

func (r *faultRelay) acceptLoop() {
	for {
		clientConn, err := r.ln.Accept()
		if err != nil {
			return
		}
		id := r.nextID.Add(1)
		backendConn, err := net.DialTimeout("tcp", r.backendAddr, 2*time.Second)
		if err != nil {
			_ = clientConn.Close()
			continue
		}
		r.mu.Lock()
		r.conns = append(r.conns, clientConn, backendConn)
		r.mu.Unlock()

		go r.pipe(id, clientConn, backendConn)
		go r.pipe(id, backendConn, clientConn)
	}
}

func (r *faultRelay) pipe(id int64, dst, src net.Conn) {
	buf := make([]byte, 32*1024)
	for {
		n, err := src.Read(buf)
		if n > 0 {
			if _, bh := r.isBlackholed(id); bh {
				// Silent drop: keep socket open without forwarding bytes, no FIN/RST.
				select {
				case <-r.closed:
					return
				case <-time.After(30 * time.Second):
					return
				}
			}
			if _, werr := dst.Write(buf[:n]); werr != nil {
				return
			}
		}
		if err != nil {
			return
		}
	}
}

type phaseResult struct {
	Mode                   string  `json:"mode"`
	HTTPProto              string  `json:"http_proto"`
	BaselineOK             int     `json:"baseline_ok"`
	BaselineTotal          int     `json:"baseline_total"`
	BaselineP99Ms          float64 `json:"baseline_p99_ms"`
	DirectProbeOK          int     `json:"direct_probe_ok"`
	DirectProbeTotal       int     `json:"direct_probe_total"`
	DirectProbeP99Ms       float64 `json:"direct_probe_p99_ms"`
	PostRecoveryWave1OK    int     `json:"post_recovery_wave1_ok"`
	PostRecoveryWave1Fail  int     `json:"post_recovery_wave1_fail"`
	PostRecoveryLaterOK    int     `json:"post_recovery_later_ok"`
	PostRecoveryLaterFail  int     `json:"post_recovery_later_fail"`
	PostRecoveryLaterP99Ms float64 `json:"post_recovery_later_p99_ms"`
	UpstreamTCPDials       int64   `json:"upstream_tcp_dials"`
	ZombieConnStuck        bool    `json:"zombie_conn_stuck"`
}

func pct(sorted []float64, p float64) float64 {
	if len(sorted) == 0 {
		return 0
	}
	idx := int(float64(len(sorted)-1) * p)
	if idx < 0 {
		idx = 0
	}
	if idx >= len(sorted) {
		idx = len(sorted) - 1
	}
	return sorted[idx]
}

func runScenario(mode string) (phaseResult, error) {
	cert, pool, err := generateSelfSignedCert()
	if err != nil {
		return phaseResult{}, err
	}

	// Start healthy TLS HTTP/2 backend.
	backendMux := http.NewServeMux()
	backendMux.HandleFunc("/api", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Backend-Proto", r.Proto)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok\n"))
	})

	tlsCfg := &tls.Config{
		Certificates: []tls.Certificate{cert},
		NextProtos:   []string{"h2"},
		MinVersion:   tls.VersionTLS12,
	}
	rawLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return phaseResult{}, err
	}
	tlsLn := tls.NewListener(rawLn, tlsCfg)
	srv := &http.Server{
		Handler:           backendMux,
		TLSConfig:         tlsCfg,
		ReadHeaderTimeout: 5 * time.Second,
	}
	go func() { _ = srv.Serve(tlsLn) }()
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
	}()

	relay, err := startFaultRelay(rawLn.Addr().String())
	if err != nil {
		return phaseResult{}, err
	}
	defer relay.close()

	targetURL := "https://" + relay.addr() + "/api"

	var dials atomic.Int64
	baseDialer := &net.Dialer{Timeout: 2 * time.Second, KeepAlive: 30 * time.Second}

	tr := &http.Transport{
		TLSClientConfig: &tls.Config{
			RootCAs:    pool,
			NextProtos: []string{"h2"},
			MinVersion: tls.VersionTLS12,
		},
		ForceAttemptHTTP2: true,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			dials.Add(1)
			return baseDialer.DialContext(ctx, network, addr)
		},
	}

	if mode == "fixed" {
		tr.ResponseHeaderTimeout = 250 * time.Millisecond
		tr.IdleConnTimeout = 10 * time.Second
		configureFixedHTTP2(tr)
	}
	defer tr.CloseIdleConnections()

	client := &http.Client{Transport: tr}

	// Phase 1: Baseline healthy traffic (establishes shared HTTP/2 connection #1).
	var proto string
	baseLats := make([]float64, 0, 12)
	baseOK := 0
	for i := 0; i < 12; i++ {
		t0 := time.Now()
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		req, _ := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil)
		resp, err := client.Do(req)
		cancel()
		if err == nil {
			proto = resp.Proto
			_, _ = io.Copy(io.Discard, resp.Body)
			_ = resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				baseOK++
				baseLats = append(baseLats, float64(time.Since(t0).Microseconds())/1000.0)
			}
		}
	}
	sort.Float64s(baseLats)

	// Phase 2: Silently blackhole TCP connection #1 (half-open zombie), while backend stays healthy.
	relay.blackholeConn(1)

	// Direct fresh-connection probe (mimics on-call running `curl https://backend/api` -> 200 OK!).
	probeTr := &http.Transport{
		TLSClientConfig: &tls.Config{
			RootCAs:    pool,
			NextProtos: []string{"h2"},
			MinVersion: tls.VersionTLS12,
		},
		ForceAttemptHTTP2: true,
	}
	probeClient := &http.Client{Transport: probeTr, Timeout: 2 * time.Second}
	probeLats := make([]float64, 0, 5)
	probeOK := 0
	for i := 0; i < 5; i++ {
		t0 := time.Now()
		resp, err := probeClient.Get(targetURL)
		if err == nil {
			_, _ = io.Copy(io.Discard, resp.Body)
			_ = resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				probeOK++
				probeLats = append(probeLats, float64(time.Since(t0).Microseconds())/1000.0)
			}
		}
	}
	probeTr.CloseIdleConnections()
	sort.Float64s(probeLats)

	// Phase 3: Upstream keeps sending traffic after backend is already healthy.
	// Wave 1 (6 requests) encounters the dead connection; Waves 2-4 (18 requests) measure
	// whether the client stays stuck on the zombie H2 connection (buggy) or self-heals (fixed).
	runWave := func(n int, perReqTimeout time.Duration) (okCnt, failCnt int, lats []float64) {
		var mu sync.Mutex
		var wg sync.WaitGroup
		for i := 0; i < n; i++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				t0 := time.Now()
				ctx, cancel := context.WithTimeout(context.Background(), perReqTimeout)
				defer cancel()
				req, _ := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil)
				resp, err := client.Do(req)
				if err != nil {
					if mode == "fixed" {
						// In fixed mode, also ensure idle dead conns are recycled on repeated timeout
						// for pre-Go 1.24 compatibility alongside Go 1.24+ HTTP2Config PingTimeout.
						tr.CloseIdleConnections()
					}
					mu.Lock()
					failCnt++
					mu.Unlock()
					return
				}
				_, _ = io.Copy(io.Discard, resp.Body)
				_ = resp.Body.Close()
				mu.Lock()
				if resp.StatusCode == http.StatusOK {
					okCnt++
					lats = append(lats, float64(time.Since(t0).Microseconds())/1000.0)
				} else {
					failCnt++
				}
				mu.Unlock()
			}()
		}
		wg.Wait()
		return okCnt, failCnt, lats
	}

	w1OK, w1Fail, _ := runWave(6, 300*time.Millisecond)
	// Wait briefly so HTTP/2 PING health check (fixed mode: 120ms+120ms) finishes evicting Conn #1.
	time.Sleep(350 * time.Millisecond)

	laterOK, laterFail := 0, 0
	laterLats := make([]float64, 0, 18)
	for wave := 0; wave < 3; wave++ {
		ok, fail, lats := runWave(6, 300*time.Millisecond)
		laterOK += ok
		laterFail += fail
		laterLats = append(laterLats, lats...)
		time.Sleep(50 * time.Millisecond)
	}
	sort.Float64s(laterLats)

	totalDials := dials.Load()
	return phaseResult{
		Mode:                   mode,
		HTTPProto:              proto,
		BaselineOK:             baseOK,
		BaselineTotal:          12,
		BaselineP99Ms:          pct(baseLats, 0.99),
		DirectProbeOK:          probeOK,
		DirectProbeTotal:       5,
		DirectProbeP99Ms:       pct(probeLats, 0.99),
		PostRecoveryWave1OK:    w1OK,
		PostRecoveryWave1Fail:  w1Fail,
		PostRecoveryLaterOK:    laterOK,
		PostRecoveryLaterFail:  laterFail,
		PostRecoveryLaterP99Ms: pct(laterLats, 0.99),
		UpstreamTCPDials:       totalDials,
		ZombieConnStuck:        totalDials == 1 && laterFail > 0,
	}, nil
}

func main() {
	mode := flag.String("mode", os.Getenv("MODE"), "buggy, fixed, or all")
	flag.Parse()
	if *mode == "" {
		*mode = "all"
	}

	var results []phaseResult
	switch *mode {
	case "buggy", "fixed":
		res, err := runScenario(*mode)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			os.Exit(1)
		}
		results = append(results, res)
	case "all":
		for _, m := range []string{"buggy", "fixed"} {
			res, err := runScenario(m)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				os.Exit(1)
			}
			results = append(results, res)
		}
	default:
		fmt.Fprintf(os.Stderr, "invalid mode %q (expected buggy, fixed, or all)\n", *mode)
		os.Exit(2)
	}

	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	if len(results) == 1 {
		_ = enc.Encode(results[0])
	} else {
		_ = enc.Encode(results)
	}
}
