/* ==========================================================================
   生产故障现场取证与排障实录 · 交互终端破案实验室 · Modules
   8 个模块：
     01–06  六大基础设施故障域破案台（每域 3 案，共覆盖 DBG-01..DBG-18 全部 18 案）
     07     值班盲测抽案（隐藏标题与章节号，只给 Pager 告警 + 波形，自行取证排除假线索再揭晓）
     08     18 案六域全景剧场（一轴直达 DBG-01..18 + DBG-19 症状反查总表）
   数据全部由 tools/export_playground_data.py 从 tools/forensics.py (seed=42) 确定性导出。
   ========================================================================== */
(function () {
  "use strict";

  const PG = window.PG;
  const { appState, awardBadge } = PG;
  const {
    $, esc, toneVar,
    sketchLine, sketchArrow, sketchRect, sketchCircle,
    svgText, wrapSvg,
    renderStatusCard, renderExplainer,
    setCaption, setPlaybackUI, stopPlayback,
  } = PG;

  const DOMAINS = [
    { id: "linux", domain: "Linux系统与内核", label: "Linux 系统与内核", tone: "red", badge: "dom_linux", icon: "🐧" },
    { id: "net", domain: "网络与边界", label: "网络与边界", tone: "blue", badge: "dom_net", icon: "🌐" },
    { id: "runtime", domain: "语言运行时", label: "语言运行时", tone: "amber", badge: "dom_runtime", icon: "⚙" },
    { id: "data", domain: "存储与数据面", label: "存储与数据面", tone: "purple", badge: "dom_data", icon: "💾" },
    { id: "k8s", domain: "云原生与平台控制面", label: "云原生与平台控制面", tone: "teal", badge: "dom_k8s", icon: "☸" },
    { id: "ai", domain: "AI基础设施与GPU", label: "AI 基础设施与 GPU", tone: "green", badge: "dom_ai", icon: "🚀" },
  ];

  const STEPS = [
    "① Pager 第一屏告警",
    "② 30 秒只读终端取证",
    "③ 逐条证伪干扰假线索",
    "④ 跨层根因定界与指标",
  ];

  function allCases() {
    return (appState.traces && Array.isArray(appState.traces.cases)) ? appState.traces.cases : [];
  }

  function casesByDomain(domainName) {
    return allCases().filter((c) => c.domain === domainName);
  }

  /* -- 手绘取证异常波形 SVG（直接消费 forensics.py 产出的 plot_spec） -- */

  function drawWaveformSvg(c, step, blind) {
    const W = 760, H = 260;
    const ps = c.plot_spec || { series: [] };
    const series = Array.isArray(ps.series) ? ps.series : [];
    let svg = "";
    const titleText = blind && step < 3
      ? "【值班盲测】实时异常观测波形（点击右侧执行取证命令后再揭晓真凶）"
      : `${c.chapter} · ${ps.title || c.title}`;
    svg += svgText(W / 2, 22, titleText, { size: 12.5, weight: 800, fill: "var(--ink)" });
    if (!blind || step >= 3) {
      svg += svgText(W / 2, 40, ps.subtitle || "", { size: 10.5, mono: true, fill: "var(--ink-muted)" });
    }

    const x0 = 64, x1 = W - 28, y0 = 56, y1 = 204;
    svg += sketchLine(x0, y1, x1, y1, { seed: `ax-${c.case_id}`, stroke: "var(--ink)", width: 1.8, single: true });
    svg += sketchLine(x0, y1, x0, y0, { seed: `ay-${c.case_id}`, stroke: "var(--ink)", width: 1.8, single: true });

    let minX = Infinity, maxX = -Infinity, minY = 0, maxY = -Infinity;
    series.forEach((s) => {
      (s.points || []).forEach(([x, y]) => {
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
        if (y < minY) minY = y;
        if (y > maxY) maxY = y;
      });
    });
    if (!isFinite(minX) || minX === maxX) { minX = 0; maxX = 100; }
    if (!isFinite(maxY) || maxY <= minY) { maxY = minY + 10; }
    maxY = maxY * 1.12;

    const px = (x) => x0 + ((x - minX) / (maxX - minX)) * (x1 - x0);
    const py = (y) => y1 - ((y - minY) / (maxY - minY)) * (y1 - y0);

    // 水平参考虚线
    for (let g = 1; g <= 3; g++) {
      const gy = y1 - (g / 3) * (y1 - y0);
      const gv = minY + (g / 3) * (maxY - minY);
      svg += sketchLine(x0, gy, x1, gy, { seed: `gr-${c.case_id}-${g}`, stroke: "var(--paper-border)", width: 1, dashed: "4 4", single: true });
      svg += svgText(x0 - 8, gy + 4, gv >= 100 ? gv.toFixed(0) : gv.toFixed(1), { size: 9.5, mono: true, fill: "var(--ink-muted)", anchor: "end" });
    }

    series.forEach((s, si) => {
      const pts = s.points || [];
      const tone = s.tone || (si === 0 ? "red" : "blue");
      const stroke = toneVar(tone, "stroke");
      const dashed = s.style === "dashed" ? "6 4" : false;
      for (let i = 0; i < pts.length - 1; i++) {
        svg += sketchLine(
          px(pts[i][0]), py(pts[i][1]),
          px(pts[i + 1][0]), py(pts[i + 1][1]),
          { seed: `pl-${c.case_id}-${si}-${i}`, stroke, width: si === 0 ? 2.6 : 2, dashed }
        );
      }
      pts.forEach(([x, y], pi) => {
        if (pi === 0 || pi === pts.length - 1 || pi % 2 === 0) {
          svg += sketchCircle(px(x), py(y), 3.4, { seed: `pt-${c.case_id}-${si}-${pi}`, fill: toneVar(tone, "fill"), stroke, width: 1.4 });
        }
      });
    });

    // 轴标注 + 图例
    svg += svgText(x0 - 10, y0 - 4, ps.y_label || "", { size: 9.5, mono: true, fill: "var(--ink-muted)", anchor: "end" });
    svg += svgText((x0 + x1) / 2, y1 + 18, `${ps.x_label || "时间"} (${ps.x_unit || "s"})`, { size: 10, mono: true, fill: "var(--ink-muted)" });
    series.forEach((s, si) => {
      const lx = x0 + 16 + si * 240;
      const ly = H - 16;
      const tone = s.tone || (si === 0 ? "red" : "blue");
      svg += sketchLine(lx, ly - 4, lx + 24, ly - 4, { seed: `lg-${c.case_id}-${si}`, stroke: toneVar(tone, "stroke"), width: 2.4, dashed: s.style === "dashed" ? "5 3" : false, single: true });
      svg += svgText(lx + 30, ly, s.name || `序列 ${si + 1}`, { size: 10.5, mono: true, fill: "var(--ink)", anchor: "start" });
    });

    return wrapSvg(W, H, svg);
  }

  /* -- 渲染单个案件的交互破案工作台 -- */

  function renderCaseBody(c, step, snapMask, rhMask, blind) {
    const al = c.alert || {};
    const snaps = c.snapshots || [];
    const rhs = c.red_herrings || [];
    const rc = c.root_cause || { mechanism: "", metrics: {} };

    let html = `<div class="forensics-pane">`;
    // 1. Pager 告警条（始终可见）
    html += `
      <div class="pager-strip">
        <strong>🚨 [${esc(al.severity || "P1")}] ${esc(al.time || "")}</strong> · <code>${esc(al.summary || "")}</code><br/>
        <span>第一屏症状：${esc(al.symptom || "")}</span>
      </div>
    `;

    // 2. 只读终端快照（step >= 1 或手动点开）
    if (step >= 1 || snapMask > 0) {
      html += snaps.map((sp, i) => {
        const opened = step >= 1 ? (step >= 2 || (snapMask & (1 << i)) !== 0 || i === 0) : (snapMask & (1 << i)) !== 0;
        if (!opened) {
          return `<div class="snap-box"><button class="action-btn" data-open-snap="${i}" type="button">▶ 执行只读命令 #${i + 1}：<code>${esc(sp.cmd)}</code></button></div>`;
        }
        return `
          <div class="snap-box">
            <div class="snap-cmd">$ ${esc(sp.cmd)}</div>
            <pre class="snap-out">${esc(sp.output)}</pre>
          </div>
        `;
      }).join("");
    }

    // 3. 干扰假线索证伪区（step >= 2 或手动点击）
    if (step >= 2 || rhMask > 0) {
      html += `<div class="rh-grid">`;
      html += rhs.map((rh, i) => {
        const done = step >= 3 || (rhMask & (1 << i)) !== 0;
        return `
          <div class="rh-card ${done ? "falsified" : ""}">
            <div class="rh-claim">${done ? "✗ 已证伪假线索" : "⚠ 干扰假线索 #" + (i + 1)}：${esc(rh.claim)}</div>
            ${done
              ? `<div style="margin-top:4px">证伪证据：${esc(rh.evidence)}</div>`
              : `<div style="margin-top:6px"><button class="action-btn" data-falsify-rh="${i}" type="button">用终端证据证伪这条线索 →</button></div>`
            }
          </div>
        `;
      }).join("");
      html += `</div>`;
    }

    // 4. 最终根因定界与定量指标（step >= 3）
    if (step >= 3) {
      const pills = Object.entries(rc.metrics || {})
        .slice(0, 8)
        .map(([k, v]) => `<span class="rc-pill">${esc(k)}=${esc(String(v))}</span>`)
        .join("");
      html += `
        <div class="rc-card">
          <div><strong>✓ ${blind ? `真凶揭晓：${esc(c.chapter)} · ${esc(c.domain)} · ${esc(c.title)}` : "跨层根因定界结论"}</strong></div>
          <div style="margin-top:6px">${esc(rc.mechanism)}</div>
          <div class="rc-metrics">${pills}</div>
        </div>
      `;
    }

    html += `</div>`;
    return html;
  }

  /* -- 工厂：生成 6 个故障域 Tab -- */

  function makeDomainTab(dom) {
    return {
      caseIdx: 0,
      step: 1,
      snapMask: 7,
      rhMask: 0,

      render() {
        const list = casesByDomain(dom.domain);
        if (!list.length) {
          $("stage-title").textContent = `${dom.icon} ${dom.label} · 现场取证`;
          $("stage-subtitle").textContent = "正在等待 ./data/forensics_cases.json 加载…";
          $("stage-host").innerHTML = `<div class="event-strip alert">未能加载 <code>./data/forensics_cases.json</code>。如通过 file:// 打开，请运行 <code>python3 -m http.server 8000</code> 后访问。</div>`;
          setCaption("", false);
          setPlaybackUI(0, 4, false);
          return;
        }
        this.caseIdx = Math.max(0, Math.min(this.caseIdx, list.length - 1));
        this.step = Math.max(0, Math.min(this.step, 3));
        const c = list[this.caseIdx];

        $("stage-title").textContent = `${c.chapter} · ${c.title}`;
        $("stage-subtitle").textContent = `${dom.label} · 取证场景 ${c.case_id}（seed=42 字节级可复现）`;
        $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${toneVar(dom.tone, "stroke")}">${STEPS[this.step]}</span>`;

        $("stage-host").innerHTML = drawWaveformSvg(c, this.step, false) + renderCaseBody(c, this.step, this.snapMask, this.rhMask, false);
        setCaption(
          this.step === 0 ? "先读残缺的第一屏 Pager 告警与异常波形，切忌凭直觉重启。"
            : this.step === 1 ? "执行 3 条只读保全命令采集终端快照，锁死内核/运行时证据。"
              : this.step === 2 ? "逐条点击证伪干扰假线索（Red Herrings），避免沿错误方向止血。"
                : `破案闭环：已定界 ${c.chapter} 根因机理并核对全部定量断言。`,
          this.step === 0
        );
        setPlaybackUI(this.step, 4, true);

        const snapsTotal = (c.snapshots || []).length;
        const rhsTotal = (c.red_herrings || []).length;
        $("invariant-panel").innerHTML = renderStatusCard(
          this.step >= 3 ? "ok" : this.step >= 2 ? "warn" : "violated",
          this.step >= 3 ? "根因定界与证据闭环" : this.step >= 2 ? "假线索证伪进行中" : "现场保全与取证中",
          `${c.chapter} · S${this.step + 1}/4`,
          [
            { label: "故障域", val: dom.label, cls: "blue" },
            { label: "只读快照", val: `${snapsTotal} 条命令`, cls: "" },
            { label: "干扰假线索", val: `${rhsTotal} 条待排除`, cls: this.step >= 3 ? "green" : "red" },
          ]
        );
        if (this.step >= 3) awardBadge(dom.badge);

        $("controls-panel").innerHTML = `
          <div class="panel-heading"><span>${dom.icon} ${dom.label}（3 案）</span></div>
          <div class="ctrl-group">
            <div class="ctrl-label"><span>切换本域故障现场</span></div>
            <div class="seg-control">
              ${list.map((it, i) => `<button class="seg-btn ${i === this.caseIdx ? "active" : ""}" data-pick-case="${i}" type="button">${esc(it.chapter)} · ${esc(it.case_id)}</button>`).join("")}
            </div>
          </div>
          <div class="ctrl-group">
            <div class="ctrl-label"><span>破案四步推进</span></div>
            <div class="seg-control">
              ${STEPS.map((lb, si) => `<button class="seg-btn ${si === this.step ? "active" : ""}" data-pick-step="${si}" type="button">${esc(lb)}</button>`).join("")}
            </div>
          </div>
        `;

        $("explainer-panel").innerHTML = renderExplainer(
          "为什么必须先 30 秒只读保全再止血？",
          `<p>线上重启或摘流虽然能暂时压低报错，但会瞬间抹掉 cgroup 计数、连接表、线程栈与内存页表快照。本案 <code>tools/forensics.py ${esc(c.case_id)} --seed 42</code> 完整保留了 3 组终端证据与 ${rhsTotal} 条干扰线索，对应原章提供完整止血与根治 Runbook。</p>`,
          `../${c.slug}/`,
          `阅读 ${c.chapter} 完整破案实录`
        );

        this._bind(c);
      },

      _bind(c) {
        $("controls-panel").querySelectorAll("[data-pick-case]").forEach((b) => {
          b.onclick = () => {
            stopPlayback();
            this.caseIdx = Number(b.dataset.pickCase);
            this.step = 1;
            this.snapMask = 7;
            this.rhMask = 0;
            this.render();
          };
        });
        $("controls-panel").querySelectorAll("[data-pick-step]").forEach((b) => {
          b.onclick = () => {
            stopPlayback();
            this.step = Number(b.dataset.pickStep);
            if (this.step >= 1) this.snapMask = 7;
            this.render();
          };
        });
        $("stage-host").querySelectorAll("[data-open-snap]").forEach((b) => {
          b.onclick = () => {
            this.snapMask |= (1 << Number(b.dataset.openSnap));
            if (this.step < 1) this.step = 1;
            this.render();
          };
        });
        $("stage-host").querySelectorAll("[data-falsify-rh]").forEach((b) => {
          b.onclick = () => {
            this.rhMask |= (1 << Number(b.dataset.falsifyRh));
            const allMask = (1 << (c.red_herrings || []).length) - 1;
            if ((this.rhMask & allMask) === allMask && this.step < 3) this.step = 3;
            this.render();
          };
        });
      },

      next() { if (this.step < 3) { this.step++; this.snapMask = 7; } else stopPlayback(); this.render(); },
      prev() { if (this.step > 0) this.step--; this.render(); },
      seek(i) { this.step = Math.max(0, Math.min(3, i)); if (this.step >= 1) this.snapMask = 7; this.render(); },
      reset() { stopPlayback(); this.step = 0; this.snapMask = 0; this.rhMask = 0; this.render(); },
    };
  }

  /* -- TAB 07: 跨 18 案值班盲测抽案 -- */

  const tabBlind = {
    seedIdx: 3,
    step: 0,
    snapMask: 0,
    rhMask: 0,

    render() {
      const list = allCases();
      if (!list.length) {
        $("stage-title").textContent = "🎲 值班盲测抽案";
        $("stage-host").innerHTML = `<div class="event-strip alert">等待加载 18 案数据集…</div>`;
        return;
      }
      this.seedIdx = ((this.seedIdx % list.length) + list.length) % list.length;
      const c = list[this.seedIdx];
      const revealed = this.step >= 3;

      $("stage-title").textContent = revealed
        ? `盲测揭晓 · ${c.chapter} · ${c.title}`
        : `🎲 值班盲测现场 #${this.seedIdx + 1}（已隐藏归属域与真凶）`;
      $("stage-subtitle").textContent = revealed
        ? `${c.domain} · ${c.case_id}`
        : "先看第一屏 Pager 与波形 → 依次点击采集只读命令 → 证伪假线索 → 揭晓真凶";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${revealed ? "var(--green-stroke)" : "var(--red-stroke)"}">${revealed ? "已破案" : "盲测进行中"}</span>`;

      $("stage-host").innerHTML = drawWaveformSvg(c, this.step, true) + renderCaseBody(c, this.step, this.snapMask, this.rhMask, true);
      setCaption(
        revealed ? `盲测通关：本案属于「${c.domain}」的 ${c.chapter}。点右侧按钮可再抽一案或跳转原章。`
          : "盲测模式已遮蔽案名与所属域：请用下方命令按钮采集证据，逐步排除假线索。",
        !revealed
      );
      setPlaybackUI(this.step, 4, true);

      $("invariant-panel").innerHTML = renderStatusCard(
        revealed ? "ok" : "warn",
        revealed ? `真凶：${c.chapter}（${c.domain}）` : "盲测推理中",
        `CASE ${this.seedIdx + 1}/18`,
        [
          { label: "当前阶段", val: STEPS[this.step], cls: "" },
          { label: "已采命令", val: `${[0,1,2].filter((i) => (this.snapMask & (1<<i)) || this.step >= 2).length}/3`, cls: "blue" },
          { label: "盲测状态", val: revealed ? "已揭晓" : "保密中", cls: revealed ? "green" : "red" },
        ]
      );
      if (revealed) awardBadge("blind_solved");

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>🎲 盲测排练控制</span></div>
        <div class="ctrl-group">
          <div class="btn-row" style="display:flex;gap:8px;flex-wrap:wrap">
            <button class="action-btn" id="blind-shuffle" type="button">换一道随机值班现场 ↻</button>
            <button class="action-btn ${revealed ? "" : "danger"}" id="blind-reveal" type="button">${revealed ? "重置重新推理" : "直接揭晓真凶与归属域"}</button>
          </div>
        </div>
        <div class="ctrl-group">
          <div class="ctrl-label"><span>按步骤推进</span></div>
          <div class="seg-control">
            ${STEPS.map((lb, si) => `<button class="seg-btn ${si === this.step ? "active" : ""}" data-bstep="${si}" type="button">${esc(lb)}</button>`).join("")}
          </div>
        </div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "如何把盲测用于团队 15 分钟值班演练？",
        `<p>主持人在大屏打开本页点「换一道随机值班现场」，让值班同学仅看第一屏告警与波形说出最先执行的 3 条只读命令；再逐条展开终端输出与假线索，看能否在 5 分钟内排除所有干扰项并命中真凶。</p>`,
        revealed ? `../${c.slug}/` : "../19-forensics-symptom-atlas/",
        revealed ? `查看 ${c.chapter} 完整破案笔记` : "DBG-19 18 案症状反查总表"
      );

      const shuf = $("blind-shuffle");
      if (shuf) {
        shuf.onclick = () => {
          stopPlayback();
          this.seedIdx = (this.seedIdx + 5) % list.length;
          this.step = 0;
          this.snapMask = 0;
          this.rhMask = 0;
          this.render();
        };
      }
      const rev = $("blind-reveal");
      if (rev) {
        rev.onclick = () => {
          stopPlayback();
          if (this.step >= 3) { this.step = 0; this.snapMask = 0; this.rhMask = 0; }
          else { this.step = 3; this.snapMask = 7; this.rhMask = 7; }
          this.render();
        };
      }
      $("controls-panel").querySelectorAll("[data-bstep]").forEach((b) => {
        b.onclick = () => {
          stopPlayback();
          this.step = Number(b.dataset.bstep);
          if (this.step >= 1) this.snapMask = 7;
          this.render();
        };
      });
      $("stage-host").querySelectorAll("[data-open-snap]").forEach((b) => {
        b.onclick = () => {
          this.snapMask |= (1 << Number(b.dataset.openSnap));
          if (this.step < 1) this.step = 1;
          this.render();
        };
      });
      $("stage-host").querySelectorAll("[data-falsify-rh]").forEach((b) => {
        b.onclick = () => {
          this.rhMask |= (1 << Number(b.dataset.falsifyRh));
          const allMask = (1 << (c.red_herrings || []).length) - 1;
          if ((this.rhMask & allMask) === allMask && this.step < 3) this.step = 3;
          this.render();
        };
      });
    },

    next() { if (this.step < 3) { this.step++; this.snapMask = 7; } else stopPlayback(); this.render(); },
    prev() { if (this.step > 0) this.step--; this.render(); },
    seek(i) { this.step = Math.max(0, Math.min(3, i)); if (this.step >= 1) this.snapMask = 7; this.render(); },
    reset() { stopPlayback(); this.step = 0; this.snapMask = 0; this.rhMask = 0; this.render(); },
  };

  /* -- TAB 08: 18 案六域全景剧场 -- */

  const tabTheater = {
    sel: 0,
    render() {
      const list = allCases();
      if (!list.length) return;
      this.sel = Math.max(0, Math.min(this.sel, list.length - 1));
      const W = 780, H = 450;
      let svg = "";
      const x0 = 56, x1 = W - 44, y = 118;
      svg += sketchLine(x0, y, x1, y, { seed: "dbg-th-sp", stroke: "var(--ink)", width: 2.4, single: true });
      svg += sketchArrow(x1 - 20, y, x1, y, { seed: "dbg-th-a", stroke: "var(--ink)", width: 2, single: true });

      DOMAINS.forEach((d, di) => {
        const xs = x0 + ((di * 3) / (list.length - 1)) * (x1 - x0);
        const xe = x0 + ((di * 3 + 2) / (list.length - 1)) * (x1 - x0);
        svg += sketchLine(xs, y - 88, xe, y - 88, { seed: `dom-br-${di}`, stroke: toneVar(d.tone, "stroke"), width: 2.2 });
        svg += svgText((xs + xe) / 2, y - 98, d.label.slice(0, 5), { size: 10, weight: 800, fill: toneVar(d.tone, "text") });
      });

      list.forEach((c, i) => {
        const domIdx = Math.min(5, Math.floor(i / 3));
        const dom = DOMAINS[domIdx];
        const x = x0 + (i / (list.length - 1)) * (x1 - x0);
        const up = i % 2 === 0;
        const yy = up ? y - 44 : y + 44;
        const active = i === this.sel;
        svg += sketchLine(x, y, x, yy + (up ? 11 : -11), { seed: `dtl-${i}`, stroke: active ? toneVar(dom.tone, "stroke") : "var(--paper-border)", width: active ? 2.4 : 1.3 });
        svg += sketchCircle(x, yy, active ? 15 : 10, { seed: `dtc-${i}`, fill: active ? toneVar(dom.tone, "fill") : "var(--paper-card)", stroke: toneVar(dom.tone, "stroke"), width: active ? 2.6 : 1.8, shadow: active });
        svg += svgText(x, yy + 3.5, String(i + 1).padStart(2, "0"), { size: active ? 10 : 8.5, mono: true, weight: 800, fill: toneVar(dom.tone, "text") });
        svg += `<g class="svg-clickable" data-th="${i}"><circle cx="${x}" cy="${yy}" r="18" fill="transparent"/></g>`;
      });

      const cur = list[this.sel];
      const curDomIdx = Math.min(5, Math.floor(this.sel / 3));
      const curDom = DOMAINS[curDomIdx];
      svg += sketchRect(56, 232, W - 112, 180, { seed: "dbg-th-card", fill: toneVar(curDom.tone, "fill"), stroke: toneVar(curDom.tone, "stroke"), width: 2.2, shadow: true });
      svg += svgText(W / 2, 266, `${curDom.icon} ${cur.chapter} · ${curDom.label}`, { size: 19, hand: true, weight: 800, fill: toneVar(curDom.tone, "text") });
      svg += svgText(W / 2, 298, cur.title.length > 42 ? cur.title.slice(0, 41) + "…" : cur.title, { size: 13, weight: 700, fill: "var(--ink)" });
      svg += svgText(W / 2, 330, `第一屏：${(cur.alert?.summary || "").slice(0, 62)}`, { size: 10.5, mono: true, fill: "var(--ink-muted)" });
      svg += svgText(W / 2, 362, `场景 ID：${cur.case_id} · ${(cur.snapshots || []).length} 条只读快照 · ${(cur.red_herrings || []).length} 条干扰假线索`, { size: 11, mono: true, fill: toneVar(curDom.tone, "stroke") });
      svg += svgText(W / 2, 392, `${this.sel + 1} / ${list.length} · 点击右侧按钮直达本案破案台`, { size: 10.5, mono: true, fill: "var(--ink-muted)" });

      $("stage-host").innerHTML = wrapSvg(W, H, svg);
      setCaption(`已选 ${cur.chapter}（${curDom.label}）：${cur.title}`, false);
      setPlaybackUI(this.sel, list.length, true);
      $("stage-title").textContent = "18 案六域全景剧场 · DBG-01 → DBG-18";
      $("stage-subtitle").textContent = "六大基础设施故障域 × 3 案，点击节点直跳对应现场取证台";
      $("stage-header-extra").innerHTML = `<span class="stamp-badge" style="color:${toneVar(curDom.tone, "stroke")}">${cur.chapter}</span>`;

      $("invariant-panel").innerHTML = renderStatusCard(
        "ok",
        `${curDom.label} · ${cur.chapter}`,
        `${this.sel + 1}/${list.length}`,
        [
          { label: "取证场景", val: cur.case_id, cls: "blue" },
          { label: "对应 Tab", val: `Tab ${curDomIdx + 1}`, cls: "" },
          { label: "总览索引", val: "DBG-19 症状矩阵", cls: "green" },
        ]
      );

      $("controls-panel").innerHTML = `
        <div class="panel-heading"><span>直达破案现场</span></div>
        <div class="ctrl-group">
          <button class="action-btn" id="th-open-case" type="button">进入「${esc(cur.chapter)}」取证实验室 →</button>
        </div>
        <div class="ctrl-group">
          <div class="btn-row" style="display:flex;gap:8px">
            <button class="action-btn" id="th-prev" type="button">← 上一案</button>
            <button class="action-btn" id="th-next" type="button">下一案 →</button>
          </div>
        </div>
      `;

      $("explainer-panel").innerHTML = renderExplainer(
        "全书 18 案如何覆盖六大基础设施域？",
        `<p>从 Linux 内核节流与脏页停顿、网络 conntrack/PMTU/DNS、运行时 JVM/Go/HTTP2、存储 MySQL/Redis/Kafka、云原生 APIServer/Webhook/OverlayFS，一路贯通到 AI 万卡集群 NCCL/vLLM/GPU ECC。每案都在浏览器里复现真实的取证命令与假线索排除链。</p>`,
        "../19-forensics-symptom-atlas/",
        "DBG-19 18 案症状反查总表"
      );

      $("stage-host").querySelectorAll("[data-th]").forEach((g) => {
        g.onclick = () => { this.sel = Number(g.dataset.th); this.render(); };
      });
      const go = $("th-open-case");
      if (go) {
        go.onclick = () => {
          const domTab = TAB_DOMAINS[curDomIdx];
          domTab.caseIdx = this.sel % 3;
          domTab.step = 1;
          domTab.snapMask = 7;
          domTab.rhMask = 0;
          PG.switchTab(curDomIdx);
        };
      }
      if ($("th-prev")) $("th-prev").onclick = () => this.prev();
      if ($("th-next")) $("th-next").onclick = () => this.next();
      awardBadge("theater_tour");
    },
    next() { const n = allCases().length || 18; this.sel = Math.min(n - 1, this.sel + 1); this.render(); },
    prev() { this.sel = Math.max(0, this.sel - 1); this.render(); },
    seek(i) { const n = allCases().length || 18; this.sel = Math.max(0, Math.min(n - 1, i)); this.render(); },
    reset() { stopPlayback(); this.sel = 0; this.render(); },
  };

  const TAB_DOMAINS = DOMAINS.map((d) => makeDomainTab(d));

  const BADGES = {
    dom_linux: { icon: "🐧", name: "内核取证官", desc: "完成 Linux 内核域至少 1 案根因定界" },
    dom_net: { icon: "🌐", name: "边界抓包手", desc: "完成网络与边界域至少 1 案根因定界" },
    dom_runtime: { icon: "⚙", name: "运行时神探", desc: "完成语言运行时域至少 1 案根因定界" },
    dom_data: { icon: "💾", name: "数据面稳手", desc: "完成存储与数据面域至少 1 案根因定界" },
    dom_k8s: { icon: "☸", name: "控制面救火员", desc: "完成云原生控制面域至少 1 案根因定界" },
    dom_ai: { icon: "🚀", name: "万卡排雷手", desc: "完成 AI 与 GPU 域至少 1 案根因定界" },
    blind_solved: { icon: "🎲", name: "盲测通关", desc: "在值班盲测模式下揭晓并复盘一案真凶" },
    theater_tour: { icon: "🗺", name: "六域巡航", desc: "打开 18 案六域全景剧场" },
  };

  const TABS = [...TAB_DOMAINS, tabBlind, tabTheater];

  const TAB_STATE_FIELDS = {
    0: ["caseIdx", "step"],
    1: ["caseIdx", "step"],
    2: ["caseIdx", "step"],
    3: ["caseIdx", "step"],
    4: ["caseIdx", "step"],
    5: ["caseIdx", "step"],
    6: ["seedIdx", "step"],
    7: ["sel"],
  };

  function onDataLoaded() {
    const cur = appState && typeof appState.tab === "number" ? TABS[appState.tab] : TABS[0];
    if (cur && typeof cur.render === "function") {
      try { cur.render(); } catch (_) { /* ignored */ }
    }
  }

  PG.boot({
    book: {
      slug: "sre-debugging-labs",
      title: "生产故障现场取证与排障实录",
      siteTitle: "生产故障现场取证与排障实录 · 交互终端破案实验室",
      home: "../",
    },
    tabs: TABS,
    badges: BADGES,
    stateFields: TAB_STATE_FIELDS,
    tracesUrl: "./data/forensics_cases.json",
    onTraces: onDataLoaded,
  });
})();
