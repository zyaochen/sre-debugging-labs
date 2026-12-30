// Lab 06 (DBG-06): DNS ndots:5 search-path amplification + UDP conntrack race/drop.
// Zero third-party dependencies: runs a real local RFC 1035 UDP DNS server and a resolver
// simulator that reproduces Kubernetes default resolv.conf (ndots:5 + 4 search paths).
package main

import (
	"encoding/binary"
	"encoding/json"
	"flag"
	"fmt"
	"math"
	"net"
	"os"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

var defaultSearchDomains = []string{
	"prod.svc.cluster.local",
	"svc.cluster.local",
	"cluster.local",
	"corp.internal",
}

type dnsServer struct {
	conn           *net.UDPConn
	maxInFlightUDP int64
	inFlight       atomic.Int64
	totalQueries   atomic.Int64
	nxdomainCount  atomic.Int64
	aAnswers       atomic.Int64
	droppedRace    atomic.Int64
	stopCh         chan struct{}
}

func startDNSServer(maxInFlight int64) (*dnsServer, error) {
	addr, err := net.ResolveUDPAddr("udp", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	conn, err := net.ListenUDP("udp", addr)
	if err != nil {
		return nil, err
	}
	s := &dnsServer{
		conn:           conn,
		maxInFlightUDP: maxInFlight,
		stopCh:         make(chan struct{}),
	}
	go s.serve()
	return s, nil
}

func (s *dnsServer) serve() {
	buf := make([]byte, 512)
	for {
		_ = s.conn.SetReadDeadline(time.Now().Add(100 * time.Millisecond))
		n, remote, err := s.conn.ReadFromUDP(buf)
		if err != nil {
			select {
			case <-s.stopCh:
				return
			default:
				if ne, ok := err.(net.Error); ok && ne.Timeout() {
					continue
				}
				return
			}
		}
		pkt := append([]byte(nil), buf[:n]...)
		go s.handlePacket(pkt, remote)
	}
}

func (s *dnsServer) handlePacket(pkt []byte, remote *net.UDPAddr) {
	if len(pkt) < 12 {
		return
	}
	s.totalQueries.Add(1)
	cur := s.inFlight.Add(1)
	defer s.inFlight.Add(-1)

	// Simulate UDP conntrack insertion race / NAT table contention when amplified
	// parallel queries exceed the tight concurrent NAT budget: silent packet drop.
	if cur > s.maxInFlightUDP {
		s.droppedRace.Add(1)
		return
	}

	// Realistic 2ms upstream resolver RTT so concurrent queries overlap.
	time.Sleep(2 * time.Millisecond)

	qname, endOff := parseQName(pkt, 12)
	if endOff+4 > len(pkt) {
		return
	}
	qtype := binary.BigEndian.Uint16(pkt[endOff : endOff+2])

	isClusterSearch := false
	for _, sd := range defaultSearchDomains {
		if strings.HasSuffix(qname, "."+sd) {
			isClusterSearch = true
			break
		}
	}

	resp := make([]byte, 0, len(pkt)+16)
	resp = append(resp, pkt[:endOff+4]...)
	// Flags: QR=1, RD=1, RA=1
	if isClusterSearch {
		s.nxdomainCount.Add(1)
		// RCODE=3 (NXDOMAIN)
		binary.BigEndian.PutUint16(resp[2:4], 0x8183)
		binary.BigEndian.PutUint16(resp[6:8], 0)
	} else {
		s.aAnswers.Add(1)
		// RCODE=0 (NOERROR)
		binary.BigEndian.PutUint16(resp[2:4], 0x8180)
		if qtype == 1 { // A record
			binary.BigEndian.PutUint16(resp[6:8], 1)
			// Name pointer to offset 12, Type A, Class IN, TTL 30, RDLEN 4, 203.0.113.42
			resp = append(resp,
				0xc0, 0x0c,
				0x00, 0x01, 0x00, 0x01,
				0x00, 0x00, 0x00, 0x1e,
				0x00, 0x04,
				203, 0, 113, 42,
			)
		} else {
			// AAAA empty NODATA
			binary.BigEndian.PutUint16(resp[6:8], 0)
		}
	}
	_, _ = s.conn.WriteToUDP(resp, remote)
}

func (s *dnsServer) close() {
	close(s.stopCh)
	_ = s.conn.Close()
}

func buildDNSQuery(id uint16, name string, qtype uint16) []byte {
	name = strings.TrimSuffix(name, ".")
	buf := make([]byte, 12, 64)
	binary.BigEndian.PutUint16(buf[0:2], id)
	binary.BigEndian.PutUint16(buf[2:4], 0x0100) // RD=1
	binary.BigEndian.PutUint16(buf[4:6], 1)      // QDCOUNT=1
	for _, label := range strings.Split(name, ".") {
		if label == "" {
			continue
		}
		buf = append(buf, byte(len(label)))
		buf = append(buf, []byte(label)...)
	}
	buf = append(buf, 0)
	var tail [4]byte
	binary.BigEndian.PutUint16(tail[0:2], qtype)
	binary.BigEndian.PutUint16(tail[2:4], 1) // IN
	buf = append(buf, tail[:]...)
	return buf
}

func parseQName(pkt []byte, off int) (string, int) {
	var labels []string
	for off < len(pkt) {
		l := int(pkt[off])
		off++
		if l == 0 {
			break
		}
		if off+l > len(pkt) {
			break
		}
		labels = append(labels, string(pkt[off:off+l]))
		off += l
	}
	return strings.Join(labels, "."), off
}

func udpQuery(serverAddr string, id uint16, name string, qtype uint16, timeout time.Duration) (rcode uint16, timedOut bool) {
	conn, err := net.DialTimeout("udp", serverAddr, timeout)
	if err != nil {
		return 2, true
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(timeout))
	if _, err := conn.Write(buildDNSQuery(id, name, qtype)); err != nil {
		return 2, true
	}
	resp := make([]byte, 512)
	n, err := conn.Read(resp)
	if err != nil || n < 12 {
		return 2, true
	}
	return binary.BigEndian.Uint16(resp[2:4]) & 0x0f, false
}

type cacheEntry struct {
	ready chan struct{}
	ip    string
}

type localDNSCache struct {
	mu      sync.Mutex
	entries map[string]*cacheEntry
}

func newLocalDNSCache() *localDNSCache {
	return &localDNSCache{entries: make(map[string]*cacheEntry)}
}

// resolveHost emulates glibc stub resolver behavior for ndots + search domains + dual-stack A/AAAA.
func resolveHost(
	serverAddr string,
	host string,
	ndots int,
	dualStack bool,
	timeout time.Duration,
	cache *localDNSCache,
	idGen *atomic.Uint32,
) (latency time.Duration, queries int, timeouts int, ok bool) {
	start := time.Now()
	var ownedEntry *cacheEntry
	if cache != nil {
		cache.mu.Lock()
		if e, exists := cache.entries[host]; exists {
			cache.mu.Unlock()
			<-e.ready
			return time.Since(start), 0, 0, e.ip != ""
		}
		ownedEntry = &cacheEntry{ready: make(chan struct{})}
		cache.entries[host] = ownedEntry
		cache.mu.Unlock()
		defer func() {
			if ownedEntry != nil {
				close(ownedEntry.ready)
			}
		}()
	}

	var candidates []string
	if strings.HasSuffix(host, ".") || strings.Count(host, ".") >= ndots {
		candidates = []string{strings.TrimSuffix(host, ".")}
	} else {
		for _, sd := range defaultSearchDomains {
			candidates = append(candidates, host+"."+sd)
		}
		candidates = append(candidates, host)
	}

	qtypes := []uint16{1}
	if dualStack {
		qtypes = []uint16{1, 28} // A + AAAA (glibc dual lookup)
	}

	for _, cand := range candidates {
		gotA := false
		for _, qt := range qtypes {
			// Single retry on timeout (mirrors resolv.conf attempts:2, compressed scale)
			for attempt := 0; attempt < 2; attempt++ {
				queries++
				id := uint16(idGen.Add(1))
				rcode, to := udpQuery(serverAddr, id, cand, qt, timeout)
				if to {
					timeouts++
					continue
				}
				if rcode == 0 && qt == 1 {
					gotA = true
				}
				break
			}
		}
		if gotA {
			if ownedEntry != nil {
				ownedEntry.ip = "203.0.113.42"
			}
			return time.Since(start), queries, timeouts, true
		}
	}
	return time.Since(start), queries, timeouts, false
}

type summary struct {
	Mode              string  `json:"mode"`
	Requests          int     `json:"requests"`
	Concurrency       int     `json:"concurrency"`
	Ndots             int     `json:"ndots"`
	LocalCache        bool    `json:"local_cache"`
	UDPQueriesTotal   int64   `json:"udp_queries_total"`
	Amplification     float64 `json:"queries_per_lookup"`
	NXDomainResponses int64   `json:"nxdomain_responses"`
	ConntrackDrops    int64   `json:"conntrack_race_drops"`
	Timeouts          int64   `json:"dns_timeouts"`
	SuccessCount      int64   `json:"success_count"`
	P50Ms             float64 `json:"p50_ms"`
	P99Ms             float64 `json:"p99_ms"`
}

func percentile(sorted []float64, p float64) float64 {
	if len(sorted) == 0 {
		return 0
	}
	idx := int(math.Ceil(p/100.0*float64(len(sorted)))) - 1
	if idx < 0 {
		idx = 0
	}
	if idx >= len(sorted) {
		idx = len(sorted) - 1
	}
	return sorted[idx]
}

func main() {
	mode := flag.String("mode", "buggy", "buggy (ndots:5, no cache) or fixed (ndots:2 + FQDN/local cache)")
	requests := flag.Int("requests", 200, "number of external host lookups")
	concurrency := flag.Int("concurrency", 24, "concurrent worker goroutines")
	flag.Parse()

	// Conntrack concurrent UDP slot cap: tight enough that 10x ndots:5 amplification
	// saturates it under 24 workers while ndots:2/cache stays completely clean.
	srv, err := startDNSServer(16)
	if err != nil {
		fmt.Fprintf(os.Stderr, "failed to start local DNS server: %v\n", err)
		os.Exit(1)
	}
	defer srv.close()

	ndots := 5
	dualStack := true
	var cache *localDNSCache
	hosts := []string{
		"api.payments.example.com",
		"auth.identity.example.com",
		"metrics.ingest.example.com",
		"storage.blob.example.com",
	}
	if *mode == "fixed" {
		ndots = 2
		dualStack = false
		cache = newLocalDNSCache()
		for i, h := range hosts {
			hosts[i] = h + "." // trailing dot FQDN avoids search-list traversal
		}
	}

	var (
		idGen     atomic.Uint32
		timeouts  atomic.Int64
		successes atomic.Int64
		latMu     sync.Mutex
		latsMs    = make([]float64, 0, *requests)
		jobs      = make(chan int, *requests)
		wg        sync.WaitGroup
	)
	for i := 0; i < *requests; i++ {
		jobs <- i
	}
	close(jobs)

	for w := 0; w < *concurrency; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for idx := range jobs {
				host := hosts[idx%len(hosts)]
				lat, _, to, ok := resolveHost(
					srv.conn.LocalAddr().String(),
					host,
					ndots,
					dualStack,
					80*time.Millisecond,
					cache,
					&idGen,
				)
				timeouts.Add(int64(to))
				if ok {
					successes.Add(1)
				}
				latMu.Lock()
				latsMs = append(latsMs, float64(lat.Microseconds())/1000.0)
				latMu.Unlock()
			}
		}()
	}
	wg.Wait()

	sort.Float64s(latsMs)
	totalQ := srv.totalQueries.Load()
	out := summary{
		Mode:              *mode,
		Requests:          *requests,
		Concurrency:       *concurrency,
		Ndots:             ndots,
		LocalCache:        cache != nil,
		UDPQueriesTotal:   totalQ,
		Amplification:     float64(totalQ) / float64(*requests),
		NXDomainResponses: srv.nxdomainCount.Load(),
		ConntrackDrops:    srv.droppedRace.Load(),
		Timeouts:          timeouts.Load(),
		SuccessCount:      successes.Load(),
		P50Ms:             percentile(latsMs, 50),
		P99Ms:             percentile(latsMs, 99),
	}
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	_ = enc.Encode(out)
}
