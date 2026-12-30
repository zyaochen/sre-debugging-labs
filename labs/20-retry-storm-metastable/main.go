// Lab 20: Metastable Retry Storm (Trigger vs Sustaining Effect) & Fast Shedding Recovery.
// Zero third-party dependencies: drives real HTTP traffic against a bounded-worker backend.
// At t=[0.6s, 1.1s] a brief 500ms slowdown (Trigger) occurs, then disappears completely.
//   - MODE=buggy: FIFO unbounded queue + 3x unbudgeted retries keep the server locked in a
//     metastable collapse AFTER the trigger is removed (expired requests consume all workers).
//   - MODE=fixed: 10% sliding Retry Budget + deadline-aware admission / fast 503 load shedding
//     let the service recover to near-100% goodput immediately after the trigger clears.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"math/rand"
	"net"
	"net/http"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

type retryBudget struct {
	mu       sync.Mutex
	window   time.Duration
	maxRatio float64
	reqs     []time.Time
	retries  []time.Time
}

func newRetryBudget(window time.Duration, maxRatio float64) *retryBudget {
	return &retryBudget{window: window, maxRatio: maxRatio}
}

func prune(ts []time.Time, cutoff time.Time) []time.Time {
	i := 0
	for i < len(ts) && ts[i].Before(cutoff) {
		i++
	}
	if i == 0 {
		return ts
	}
	copy(ts, ts[i:])
	return ts[:len(ts)-i]
}

func (b *retryBudget) recordReq() {
	b.mu.Lock()
	now := time.Now()
	cutoff := now.Add(-b.window)
	b.reqs = append(prune(b.reqs, cutoff), now)
	b.retries = prune(b.retries, cutoff)
	b.mu.Unlock()
}

func (b *retryBudget) allowRetry() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	now := time.Now()
	cutoff := now.Add(-b.window)
	b.reqs = prune(b.reqs, cutoff)
	b.retries = prune(b.retries, cutoff)
	allowed := int(float64(len(b.reqs)) * b.maxRatio)
	if allowed < 1 {
		allowed = 1
	}
	if len(b.retries) >= allowed {
		return false
	}
	b.retries = append(b.retries, now)
	return true
}

type phaseStats struct {
	LogicalRequests int64   `json:"logical_requests"`
	LogicalSuccess  int64   `json:"logical_success"`
	BackendAttempts int64   `json:"backend_attempts"`
	SuccessRatePct  float64 `json:"success_rate_pct"`
	RetryAmpFactor  float64 `json:"retry_amplification"`
}

type report struct {
	Mode          string     `json:"mode"`
	PreTrigger    phaseStats `json:"pre_trigger"`
	DuringTrigger phaseStats `json:"during_trigger"`
	PostRecovery  phaseStats `json:"post_recovery"`
	WastedWork    int64      `json:"backend_wasted_expired_work"`
	ShedFast503   int64      `json:"backend_fast_shed_503"`
}

type job struct {
	deadlineMs int64
	done       chan int
}

func main() {
	mode := flag.String("mode", "buggy", "buggy (unbounded FIFO + unbudgeted retries) or fixed (retry budget + deadline shed)")
	flag.Parse()

	fixed := *mode == "fixed"

	var (
		triggerActive atomic.Bool
		wastedWork    atomic.Int64
		fastShed      atomic.Int64
		stopWorkers   = make(chan struct{})
	)

	// Backend: 4 workers, normal work = 12ms (~333 RPS capacity), trigger = 75ms.
	queueCap := 4096
	if fixed {
		queueCap = 12 // bounded queue -> shed fast instead of building multi-second stale backlog
	}
	queue := make(chan job, queueCap)

	var workerWG sync.WaitGroup
	for w := 0; w < 4; w++ {
		workerWG.Add(1)
		go func() {
			defer workerWG.Done()
			for {
				select {
				case <-stopWorkers:
					return
				case j := <-queue:
					// In fixed mode, skip work whose caller deadline has already expired.
					if fixed && j.deadlineMs > 0 && time.Now().UnixMilli() >= j.deadlineMs {
						fastShed.Add(1)
						j.done <- http.StatusServiceUnavailable
						continue
					}
					d := 12 * time.Millisecond
					if triggerActive.Load() {
						d = 75 * time.Millisecond
					}
					time.Sleep(d)
					if j.deadlineMs > 0 && time.Now().UnixMilli() > j.deadlineMs {
						wastedWork.Add(1)
					}
					j.done <- http.StatusOK
				}
			}
		}()
	}

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		fmt.Fprintf(os.Stderr, "listen: %v\n", err)
		os.Exit(1)
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/api", func(w http.ResponseWriter, r *http.Request) {
		dl, _ := strconv.ParseInt(r.Header.Get("X-Deadline-Ms"), 10, 64)
		j := job{deadlineMs: dl, done: make(chan int, 1)}
		if fixed {
			select {
			case queue <- j:
			default:
				fastShed.Add(1)
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
		} else {
			queue <- j
		}
		code := <-j.done
		w.WriteHeader(code)
	})

	srv := &http.Server{Handler: mux, ReadHeaderTimeout: 2 * time.Second}
	go func() { _ = srv.Serve(ln) }()
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
		close(stopWorkers)
		workerWG.Wait()
	}()

	client := &http.Client{
		Transport: &http.Transport{
			MaxIdleConns:        256,
			MaxIdleConnsPerHost: 256,
		},
	}

	budget := newRetryBudget(2*time.Second, 0.10)
	targetURL := "http://" + ln.Addr().String() + "/api"

	type atomicPhase struct {
		req  atomic.Int64
		ok   atomic.Int64
		atts atomic.Int64
	}
	phases := [3]*atomicPhase{{}, {}, {}}
	var curPhase atomic.Int32 // 0=pre, 1=trigger, 2=post-recovery

	// Timeline:
	//   [0.0s, 0.6s): Pre-trigger steady state (~220 RPS, healthy ~66% utilization)
	//   [0.6s, 1.1s): Brief 500ms trigger slowdown
	//   [1.1s, 3.0s): Trigger completely gone; observe whether system self-recovers or stays locked
	start := time.Now()
	go func() {
		time.Sleep(600 * time.Millisecond)
		curPhase.Store(1)
		triggerActive.Store(true)
		time.Sleep(500 * time.Millisecond)
		triggerActive.Store(false)
		// Allow 300ms settling grace after trigger removal before scoring recovery window.
		time.Sleep(300 * time.Millisecond)
		curPhase.Store(2)
	}()

	ticker := time.NewTicker(4500 * time.Microsecond) // ~222 RPS steady offered load
	defer ticker.Stop()

	var reqWG sync.WaitGroup
	var seed atomic.Int64
	endAt := start.Add(3000 * time.Millisecond)

	for now := range ticker.C {
		if now.After(endAt) {
			break
		}
		pIdx := curPhase.Load()
		reqWG.Add(1)
		go func(pi int32, s int64) {
			defer reqWG.Done()
			rng := rand.New(rand.NewSource(s))
			p := phases[pi]
			p.req.Add(1)
			budget.recordReq()

			maxAttempts := 4 // 1 primary + up to 3 retries
			if fixed {
				maxAttempts = 2
			}
			perAttemptTimeout := 55 * time.Millisecond
			overallDeadline := time.Now().Add(180 * time.Millisecond)

			for attempt := 1; attempt <= maxAttempts; attempt++ {
				if time.Now().After(overallDeadline) {
					return
				}
				p.atts.Add(1)
				tOut := perAttemptTimeout
				if rem := time.Until(overallDeadline); rem < tOut {
					tOut = rem
				}
				ctx, cancel := context.WithTimeout(context.Background(), tOut)
				req, _ := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil)
				req.Header.Set("X-Deadline-Ms", strconv.FormatInt(time.Now().Add(tOut).UnixMilli(), 10))
				resp, err := client.Do(req)
				cancel()
				if err == nil {
					_, _ = io.Copy(io.Discard, resp.Body)
					resp.Body.Close()
					if resp.StatusCode == http.StatusOK {
						p.ok.Add(1)
						return
					}
				}
				if attempt == maxAttempts {
					return
				}
				if fixed {
					if !budget.allowRetry() {
						return
					}
					backoff := time.Duration(rng.Intn(15)+5) * time.Millisecond
					time.Sleep(backoff)
				}
			}
		}(pIdx, seed.Add(1))
	}
	reqWG.Wait()

	toStats := func(a *atomicPhase) phaseStats {
		r := a.req.Load()
		ok := a.ok.Load()
		at := a.atts.Load()
		rate := 0.0
		amp := 0.0
		if r > 0 {
			rate = float64(ok) * 100.0 / float64(r)
			amp = float64(at) / float64(r)
		}
		return phaseStats{
			LogicalRequests: r,
			LogicalSuccess:  ok,
			BackendAttempts: at,
			SuccessRatePct:  rate,
			RetryAmpFactor:  amp,
		}
	}

	rep := report{
		Mode:          *mode,
		PreTrigger:    toStats(phases[0]),
		DuringTrigger: toStats(phases[1]),
		PostRecovery:  toStats(phases[2]),
		WastedWork:    wastedWork.Load(),
		ShedFast503:   fastShed.Load(),
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(rep)
}
