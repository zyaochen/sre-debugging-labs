package main

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"net/http"
	_ "net/http/pprof"
	"os"
	"runtime"
	"sort"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

const (
	numShards          = 64
	buggyLeaksPerReq   = 8
	buggyCriticalSleep = 4 * time.Millisecond
)

type shard struct {
	mu    sync.Mutex
	count uint64
	_     [48]byte // cache-line padding to avoid false sharing
}

type appState struct {
	mode          string
	globalMu      sync.Mutex
	globalCount   uint64
	shards        [numShards]shard
	leakedCount   atomic.Int64
	totalReqs     atomic.Int64
	waitMu        sync.Mutex
	waitMicros    []int64
	auditCh      chan uint64
	auditDropped atomic.Int64
}

func newAppState(mode string) *appState {
	st := &appState{
		mode:    mode,
		auditCh: make(chan uint64, 1024),
	}
	if mode == "fixed" {
		// Bounded background worker draining audit events cleanly.
		go func() {
			for range st.auditCh {
				// Simulate non-blocking audit drain.
			}
		}()
	}
	return st
}

func (s *appState) recordWait(d time.Duration) {
	us := d.Microseconds()
	s.waitMu.Lock()
	if len(s.waitMicros) < 50000 {
		s.waitMicros = append(s.waitMicros, us)
	}
	s.waitMu.Unlock()
}

func cpuHashWork(seed uint64) uint64 {
	var buf [8]byte
	binary.LittleEndian.PutUint64(buf[:], seed)
	sum := sha256.Sum256(buf[:])
	return binary.LittleEndian.Uint64(sum[:8])
}

func (s *appState) handleWork(w http.ResponseWriter, r *http.Request) {
	reqID := uint64(s.totalReqs.Add(1))

	if s.mode == "buggy" {
		// Bug 1: Unbounded goroutine leak.
		// Each request spawns background goroutines attempting to send on an
		// unbuffered channel that nobody ever reads, with no context cancellation.
		for i := 0; i < buggyLeaksPerReq; i++ {
			ch := make(chan struct{})
			// Keep a pinned buffer per leaked goroutine so heap grows visibly too.
			go func(id uint64) {
				buf := make([]byte, 4096)
				buf[0] = byte(id)
				s.leakedCount.Add(1)
				ch <- struct{}{} // blocks forever: goroutine leak!
				_ = buf[0]
			}(reqID)
		}

		// Bug 2: Coarse global sync.Mutex held > 1ms under contention.
		// Waiting > 1ms flips Go's sync.Mutex into starvation mode (mutexStarving),
		// serializing waiters in FIFO order and creating a severe P99/P999 cliff.
		t0 := time.Now()
		s.globalMu.Lock()
		wait := time.Since(t0)
		s.recordWait(wait)

		// Slow I/O or heavy work mistakenly placed inside the critical section.
		time.Sleep(buggyCriticalSleep)
		s.globalCount += cpuHashWork(reqID) & 0xff
		s.globalMu.Unlock()

		w.Header().Set("X-Mode", "buggy")
		w.Header().Set("X-Mutex-Wait-Us", strconv.FormatInt(wait.Microseconds(), 10))
		w.WriteHeader(http.StatusOK)
		_, _ = fmt.Fprintf(w, "ok mode=buggy wait_us=%d\n", wait.Microseconds())
		return
	}

	// Fixed path:
	// 1. Bounded non-blocking audit dispatch with explicit timeout / drop policy (0 leaked goroutines).
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Millisecond)
	defer cancel()
	select {
	case s.auditCh <- reqID:
	case <-ctx.Done():
		s.auditDropped.Add(1)
	default:
		s.auditDropped.Add(1)
	}

	// 2. Move slow I/O/work OUTSIDE the critical section and shard the counter lock.
	// Doing the exact same 3ms work outside the mutex lets all 32 workers run in parallel.
	time.Sleep(buggyCriticalSleep)
	delta := cpuHashWork(reqID) & 0xff
	sh := &s.shards[reqID%numShards]

	t0 := time.Now()
	sh.mu.Lock()
	wait := time.Since(t0)
	sh.count += delta
	sh.mu.Unlock()
	s.recordWait(wait)

	w.Header().Set("X-Mode", "fixed")
	w.Header().Set("X-Mutex-Wait-Us", strconv.FormatInt(wait.Microseconds(), 10))
	w.WriteHeader(http.StatusOK)
	_, _ = fmt.Fprintf(w, "ok mode=fixed wait_us=%d\n", wait.Microseconds())
}

type statsResp struct {
	Mode              string  `json:"mode"`
	Goroutines        int     `json:"goroutines"`
	LeakedGoroutines  int64   `json:"leaked_goroutines"`
	TotalRequests     int64   `json:"total_requests"`
	HeapAllocBytes    uint64  `json:"heap_alloc_bytes"`
	MutexWaitP50Ms    float64 `json:"mutex_wait_p50_ms"`
	MutexWaitP99Ms    float64 `json:"mutex_wait_p99_ms"`
	MutexWaitMaxMs    float64 `json:"mutex_wait_max_ms"`
	MutexWaitSamples  int     `json:"mutex_wait_samples"`
}

func percentileInt64(sorted []int64, p float64) float64 {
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
	return float64(sorted[idx]) / 1000.0
}

func (s *appState) handleStats(w http.ResponseWriter, _ *http.Request) {
	var ms runtime.MemStats
	runtime.ReadMemStats(&ms)

	s.waitMu.Lock()
	cp := make([]int64, len(s.waitMicros))
	copy(cp, s.waitMicros)
	s.waitMu.Unlock()
	sort.Slice(cp, func(i, j int) bool { return cp[i] < cp[j] })

	resp := statsResp{
		Mode:             s.mode,
		Goroutines:       runtime.NumGoroutine(),
		LeakedGoroutines: s.leakedCount.Load(),
		TotalRequests:    s.totalReqs.Load(),
		HeapAllocBytes:   ms.HeapAlloc,
		MutexWaitP50Ms:   percentileInt64(cp, 0.50),
		MutexWaitP99Ms:   percentileInt64(cp, 0.99),
		MutexWaitMaxMs:   percentileInt64(cp, 1.00),
		MutexWaitSamples: len(cp),
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(resp)
}

func runServer(addr, mode string) {
	runtime.SetMutexProfileFraction(1)
	runtime.SetBlockProfileRate(1)

	st := newAppState(mode)
	mux := http.NewServeMux()
	mux.HandleFunc("/work", st.handleWork)
	mux.HandleFunc("/stats", st.handleStats)
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("ok\n"))
	})
	// Mount net/http/pprof handlers from DefaultServeMux.
	mux.Handle("/debug/pprof/", http.DefaultServeMux)

	srv := &http.Server{
		Addr:              addr,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}
	log.Printf("[lab08] listening on %s mode=%s gomaxprocs=%d", addr, mode, runtime.GOMAXPROCS(0))
	if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatalf("server error: %v", err)
	}
}

type loadReport struct {
	Target      string  `json:"target"`
	Requests    int     `json:"requests"`
	Concurrency int     `json:"concurrency"`
	Errors      int     `json:"errors"`
	P50Ms       float64 `json:"p50_ms"`
	P95Ms       float64 `json:"p95_ms"`
	P99Ms       float64 `json:"p99_ms"`
	P999Ms      float64 `json:"p999_ms"`
	MaxMs       float64 `json:"max_ms"`
}

func runLoad(target string, totalReqs, concurrency int) {
	client := &http.Client{
		Timeout: 10 * time.Second,
		Transport: &http.Transport{
			MaxIdleConns:        concurrency * 2,
			MaxIdleConnsPerHost: concurrency * 2,
		},
	}

	jobs := make(chan int, totalReqs)
	for i := 0; i < totalReqs; i++ {
		jobs <- i
	}
	close(jobs)

	var mu sync.Mutex
	latMicros := make([]int64, 0, totalReqs)
	var errCount atomic.Int64

	var wg sync.WaitGroup
	for w := 0; w < concurrency; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for range jobs {
				t0 := time.Now()
				resp, err := client.Get(target)
				if err != nil {
					errCount.Add(1)
					continue
				}
				_, _ = io.Copy(io.Discard, resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode != http.StatusOK {
					errCount.Add(1)
					continue
				}
				d := time.Since(t0).Microseconds()
				mu.Lock()
				latMicros = append(latMicros, d)
				mu.Unlock()
			}
		}()
	}
	wg.Wait()

	sort.Slice(latMicros, func(i, j int) bool { return latMicros[i] < latMicros[j] })
	rep := loadReport{
		Target:      target,
		Requests:    totalReqs,
		Concurrency: concurrency,
		Errors:      int(errCount.Load()),
		P50Ms:       percentileInt64(latMicros, 0.50),
		P95Ms:       percentileInt64(latMicros, 0.95),
		P99Ms:       percentileInt64(latMicros, 0.99),
		P999Ms:      percentileInt64(latMicros, 0.999),
		MaxMs:       percentileInt64(latMicros, 1.00),
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(rep)
}

func main() {
	role := flag.String("role", "server", "server or load")
	addr := flag.String("addr", "127.0.0.1:18088", "listen address for server role")
	mode := flag.String("mode", os.Getenv("MODE"), "buggy or fixed")
	target := flag.String("target", "http://127.0.0.1:18088/work", "target URL for load role")
	requests := flag.Int("requests", 320, "total requests for load role")
	concurrency := flag.Int("concurrency", 32, "concurrent workers for load role")
	flag.Parse()

	if *mode == "" {
		*mode = "buggy"
	}

	switch *role {
	case "server":
		if *mode != "buggy" && *mode != "fixed" {
			log.Fatalf("invalid mode %q (expected buggy or fixed)", *mode)
		}
		runServer(*addr, *mode)
	case "load":
		runLoad(*target, *requests, *concurrency)
	default:
		log.Fatalf("invalid role %q (expected server or load)", *role)
	}
}
