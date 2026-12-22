(function () {
  'use strict';

  var DATA = window.__TASK_ANALYSIS__;
  var app = document.getElementById('app');
  if (!DATA || !Array.isArray(DATA.tasks) || DATA.tasks.length === 0) {
    app.innerHTML = '<div class="empty" style="padding:24px">没有可分析的任务 JSON。</div>';
    return;
  }

  var tasks = DATA.tasks;
  var state = {
    taskId: initialTaskId(),
    statusFilter: 'all',
    keyword: '',
    segmentStage: null
  };

  var STATUS_META = {
    completed: { label: '已完成', cls: 'ok' },
    completed_with_warnings: { label: '带告警完成', cls: 'warn' },
    failed: { label: '失败', cls: 'fail' }
  };

  var PHASE_COLORS = ['#3b82f6', '#0ea5e9', '#14b8a6', '#8b5cf6', '#f59e0b', '#ef4444', '#64748b', '#22c55e'];

  var PHASE_LABELS = {
    queued: '排队中',
    probing: '探测输入',
    sampling: '生成参考抽样',
    searching: '质量搜索',
    encoding: '正式编码',
    verifying: '独立验证',
    expanded_verification: '扩抽验证',
    completed: '已完成',
    completed_with_warnings: '带告警完成',
    quality_target_unreachable: '质量目标不可达',
    search_unstable: '搜索不稳定',
    failed: '失败',
    interrupted: '已中断',
    cancelled: '已取消'
  };

  var REASON_LABELS = {
    'probe input': '探测输入信息',
    'materialize reference samples': '生成参考抽样片段',
    'quality search': '执行质量搜索',
    'full encode + output validation': '正式编码并校验输出',
    'independent verification': '执行独立验证',
    'expanded verification': '执行扩抽验证',
    'finalize verification': '完成验证并收尾',
    'completed': '流程完成',
    'vmaf_frame_count_mismatch': 'VMAF 帧数不匹配',
    'recomputed expanded verification after frame-count fix': '修复帧数估算后重新计算扩抽验证',
    'batch_interrupted_before_start': '批处理开始前被中断',
    'resume': '恢复任务',
    'preflight': '执行预检',
    'quality_target_unreachable': '质量目标不可达',
    'search_unstable': '搜索不稳定',
    'search_failed': '搜索失败',
    'no_candidates': '没有可用候选',
    'output_validation_failed': '输出校验未通过',
    'output_missing': '未生成输出文件',
    'output_empty': '输出文件为空',
    'encoder_preflight_failed': '编码器预检失败',
    'decode_check_failed': '解码检查失败',
    'ffmpeg_failed': 'FFmpeg 执行失败',
    'ffprobe_failed': 'FFprobe 探测失败',
    'process_timeout': '进程超时',
    'interrupted': '任务被中断',
    'cancelled': '任务已取消',
    'internal_error': '内部错误'
  };

  var NORMAL_REASONS = {
    'probe input': true,
    'materialize reference samples': true,
    'quality search': true,
    'full encode + output validation': true,
    'independent verification': true,
    'expanded verification': true,
    'completed': true
  };

  function phaseLabel(phase) {
    return PHASE_LABELS[phase] || phase || '—';
  }

  function reasonLabel(reason) {
    var text = String(reason == null ? '' : reason);
    if (!text) return '—';
    if (REASON_LABELS[text]) return REASON_LABELS[text];
    if (text.indexOf('forced:') === 0) {
      var code = text.slice(7);
      return '强制终止：' + (REASON_LABELS[code] || code);
    }
    return text;
  }

  var STAGE_LABELS = {
    search: '质量搜索',
    verification: '独立验证',
    expanded_verification: '扩抽验证'
  };

  var VERIFY_REASON_LABELS = {
    verification_mean_below_target: '验证平均 VMAF 低于目标',
    verification_p5_below_minimum: '验证 p5 VMAF 低于下限',
    segment_spread_too_large: '片段间 VMAF 离散度过大',
    search_verify_diff_too_large: '搜索与验证均值差异过大',
    anomalous_segments_detected: '检测到异常片段',
    segment_mean_below_target: '片段平均 VMAF 低于目标',
    segment_p5_below_minimum: '片段 p5 VMAF 低于下限'
  };

  function stageLabel(stage) {
    return STAGE_LABELS[stage] || stage || '—';
  }

  function verifyReasonLabel(code) {
    return VERIFY_REASON_LABELS[code] || code;
  }

  function translateTriggerReason(reason) {
    var text = String(reason == null ? '' : reason);
    var idx = text.indexOf(':');
    if (idx < 0) return text;
    var code = text.slice(0, idx).trim();
    var detail = text.slice(idx + 1).trim();
    var label = VERIFY_REASON_LABELS[code];
    if (!label) return text;
    if (code === 'anomalous_segments_detected') return label + '：' + detail + ' 个';
    return label + '：' + detail;
  }

  function translateAnomalyReason(reason) {
    var text = String(reason == null ? '' : reason);
    var parts = text.split(';').map(function (part) { return part.trim(); }).filter(function (part) { return !!part; });
    if (!parts.length) return text;
    return parts.map(function (part) {
      var m = part.match(/^([A-Za-z0-9_]+)\s*(?:\((.*)\)|:(.*))?$/);
      if (!m) return part;
      var code = m[1];
      var parenDetail = m[2];
      var colonDetail = m[3];
      var label = VERIFY_REASON_LABELS[code];
      if (!label) return part;
      if (parenDetail != null) return label + '（' + parenDetail + '）';
      if (colonDetail != null) {
        if (code === 'anomalous_segments_detected') return label + '：' + colonDetail.trim() + ' 个';
        return label + '：' + colonDetail.trim();
      }
      return label;
    }).join('；');
  }

  function formatFailReason(reason) {
    var text = String(reason == null ? '' : reason);
    var m = text.match(/^(\w+)\s+([-\d.]+)\s*([<>]=?)\s*(\w+)\s+([-\d.]+)$/);
    if (m) return m[1] + '(' + m[2] + ' ' + m[3] + ' ' + m[5] + ')';
    return text;
  }

  function formatBounds(bounds) {
    if (!bounds || typeof bounds !== 'object' || Array.isArray(bounds)) return '—';
    var parts = [];
    var name = bounds.param_name != null && bounds.param_name !== '' ? String(bounds.param_name) : '';
    if (bounds.min_value != null && bounds.max_value != null) {
      parts.push((name ? name + ' ' : '') + bounds.min_value + ' ~ ' + bounds.max_value);
    } else if (bounds.min_value != null) {
      parts.push((name ? name + ' ' : '') + '≥ ' + bounds.min_value);
    } else if (bounds.max_value != null) {
      parts.push((name ? name + ' ' : '') + '≤ ' + bounds.max_value);
    } else if (name) {
      parts.push(name);
    }
    if (bounds.initial_value != null) parts.push('初始值 ' + bounds.initial_value);
    if (bounds.higher_native_is_higher_quality === true) parts.push('数值越大质量越高');
    else if (bounds.higher_native_is_higher_quality === false) parts.push('数值越小质量越高');
    if (!parts.length) return JSON.stringify(bounds);
    return parts.join(' · ');
  }

  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function fmt(value, digits) {
    if (value == null || isNaN(Number(value))) return '—';
    return Number(value).toFixed(digits == null ? 2 : digits);
  }

  function fmtInt(value) {
    if (value == null || isNaN(Number(value))) return '—';
    return String(Math.round(Number(value)));
  }

  function fmtBytes(value) {
    if (value == null || isNaN(Number(value))) return '—';
    var n = Number(value);
    if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
    if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
    if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
    return n + ' B';
  }

  function fmtDur(seconds) {
    if (seconds == null || isNaN(Number(seconds))) return '—';
    var s = Number(seconds);
    if (s < 60) return s.toFixed(1) + 's';
    var m = Math.floor(s / 60);
    var rest = s - m * 60;
    if (m < 60) return m + 'm ' + rest.toFixed(0) + 's';
    var h = Math.floor(m / 60);
    return h + 'h ' + (m - h * 60) + 'm ' + rest.toFixed(0) + 's';
  }

  function fmtTime(iso) {
    if (!iso) return '—';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return d.toLocaleString('zh-CN', {
      hour12: false, month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit'
    });
  }

  function badge(status) {
    var meta = STATUS_META[status] || { label: status, cls: 'muted' };
    return '<span class="badge ' + meta.cls + '">' + esc(meta.label) + '</span>';
  }

  function vmafCls(value, target, p5) {
    if (value == null) return 'muted';
    if (target != null && value >= target) return 'ok';
    if (p5 != null && value >= p5) return 'warn';
    if (target == null && p5 == null) return 'info';
    return 'fail';
  }

  function metric(label, value, sub, cls) {
    return '<div class="metric ' + (cls || '') + '">' +
      '<div class="lbl">' + esc(label) + '</div>' +
      '<div class="val">' + esc(value) + '</div>' +
      (sub ? '<div class="sub">' + esc(sub) + '</div>' : '') +
      '</div>';
  }

  function kv(label, value) {
    return '<div class="kv"><div class="k">' + esc(label) + '</div><div class="v">' + value + '</div></div>';
  }

  function initialTaskId() {
    var hash = window.location.hash || '';
    var match = hash.match(/task=([^&]+)/);
    if (match) {
      var id = decodeURIComponent(match[1]);
      if (tasks.some(function (t) { return t.task_id === id; })) return id;
    }
    return tasks[0].task_id;
  }

  function currentTask() {
    for (var i = 0; i < tasks.length; i++) {
      if (tasks[i].task_id === state.taskId) return tasks[i];
    }
    return tasks[0];
  }

  // ---------- 顶栏与侧栏 ----------

  function renderSummary() {
    var s = DATA.summary || {};
    var items = [
      ['任务总数', s.total || tasks.length, ''],
      ['已完成', s.completed || 0, 'ok'],
      ['带告警', s.completed_with_warnings || 0, 'warn'],
      ['失败', s.failed || 0, 'fail']
    ];
    if (s.other) items.push(['其他终态', s.other, '']);
    return items.map(function (it) {
      return '<div class="kpi ' + it[2] + '"><div class="num">' + esc(it[1]) + '</div><div class="lbl">' + esc(it[0]) + '</div></div>';
    }).join('');
  }

  function renderSidebar() {
    var kw = state.keyword.trim().toLowerCase();
    var filtered = tasks.filter(function (t) {
      if (state.statusFilter !== 'all' && t.status_key !== state.statusFilter) return false;
      if (!kw) return true;
      return (t.task_id + ' ' + (t.input.name || '') + ' ' + (t.input.path || '')).toLowerCase().indexOf(kw) >= 0;
    });
    if (filtered.length === 0) {
      return '<div class="empty">没有匹配的任务</div>';
    }
    return filtered.map(function (t) {
      var ver = t.verification;
      var meta = [];
      meta.push('Q=' + (t.search && t.search.selected_quality != null ? t.search.selected_quality : '—'));
      if (ver && ver.mean_vmaf != null) meta.push('VMAF ' + fmt(ver.mean_vmaf));
      meta.push(fmtDur(t.elapsed_seconds));
      return '<div class="task-item' + (t.task_id === state.taskId ? ' active' : '') + '" data-id="' + esc(t.task_id) + '">' +
        '<div class="name">' + esc(t.input.name || t.task_id) + '</div>' +
        '<div class="meta">' + badge(t.status) + meta.map(function (m) { return '<span>' + esc(m) + '</span>'; }).join('') + '</div>' +
        '</div>';
    }).join('');
  }

  // ---------- 各分析区块 ----------

  function renderHeaderCard(t) {
    var q = t.quality || {};
    var ratioText = '—';
    if (t.compression_ratio != null) {
      var delta = (1 - t.compression_ratio) * 100;
      ratioText = fmt(t.compression_ratio * 100, 1) + '%' +
        ' <span class="hint">（' + (delta >= 0 ? '较原文件减少 ' : '较原文件增加 ') + fmt(Math.abs(delta), 1) + '%）</span>';
    }
    var html = '<section class="card">' +
      '<h2>' + esc(t.input.name || t.task_id) + ' ' + badge(t.status) +
      ' <span class="hint mono">' + esc(t.task_id) + '</span></h2>' +
      '<div class="kv-grid">' +
      kv('输入路径', '<span class="mono">' + esc(t.input.path || '—') + '</span>') +
      kv('输出路径', '<span class="mono">' + esc(t.output_path || '—') + '</span>') +
      kv('原文件大小', esc(fmtBytes(t.input.size))) +
      kv('目标文件大小', esc(fmtBytes(t.output_size))) +
      kv('压缩率', ratioText) +
      kv('编码器', esc(t.encoder || '—')) +
      kv('原视频编码', esc(t.input.video_codec || '—')) +
      kv('目标视频编码', esc(t.target_video_codec || '—')) +
      kv('质量参数', esc((t.encoder_quality_param || '—') + ' = ' + (t.search && t.search.selected_quality != null ? t.search.selected_quality : '—'))) +
      kv('像素格式 / 后端', esc((t.pix_fmt || '—') + ' / ' + (t.vmaf_backend || '—'))) +
      kv('目标阈值', 'mean ≥ ' + fmt(q.target_vmaf, 1) + ' / p5 ≥ ' + fmt(q.p5_minimum, 1)) +
      kv('总耗时', fmtDur(t.elapsed_seconds)) +
      kv('尝试次数', esc(t.attempts)) +
      '</div>';
    if (t.error) {
      html += '<div class="banner fail"><strong>错误 ' + esc(t.error.code) + '</strong>：' + esc(t.error.message) +
        (t.error.hint ? '<br>建议：' + esc(t.error.hint) : '') + '</div>';
    }
    (t.warnings || []).forEach(function (w) {
      html += '<div class="banner warn">告警：' + esc(w) + '</div>';
    });
    html += '</section>';
    return html;
  }

  function renderKpiCard(t) {
    var q = t.quality || {};
    var s = t.search;
    var ver = t.verification;
    var exp = t.expanded;
    var sel = s && s.selected;
    var html = '<section class="card"><h2>关键指标</h2><div class="metric-row">';
    html += metric('搜索 mean VMAF', s && s.selected ? fmt(s.selected.mean_vmaf) : '—',
      s && s.selected ? 'p5 ' + fmt(s.selected.p5_vmaf) : '无搜索结果', sel ? vmafCls(sel.mean_vmaf, q.target_vmaf, q.p5_minimum) : '');
    html += metric('验证 mean VMAF', ver ? fmt(ver.mean_vmaf) : '—',
      ver ? 'p5 ' + fmt(ver.p5_vmaf) + ' · ' + (ver.passed ? '通过' : '未通过') : '未执行',
      ver ? vmafCls(ver.mean_vmaf, q.target_vmaf, q.p5_minimum) : '');
    html += metric('扩抽 mean VMAF', exp ? fmt(exp.mean_vmaf) : '—',
      exp ? 'p5 ' + fmt(exp.p5_vmaf) + ' · ' + (exp.passed ? '通过' : '未通过') : '未执行 / 无结果',
      exp ? vmafCls(exp.mean_vmaf, q.target_vmaf, q.p5_minimum) : '');
    html += metric('搜索轮次', s ? (s.attempts != null ? s.attempts : '—') + ' / ' + (s.max_attempts != null ? s.max_attempts : '—') : '—',
      s && s.status ? s.status : '', '');
    html += metric('异常项', t.anomalies && t.anomalies.total != null ? t.anomalies.total : '—',
      '搜索耗时 ' + fmtDur(s && s.elapsed_seconds), (t.anomalies && t.anomalies.total) ? 'warn' : 'ok');
    html += '</div></section>';
    return html;
  }

  function renderPhaseCard(t) {
    var phases = t.phases || [];
    if (phases.length === 0) {
      return '<section class="card"><h2>阶段时间线</h2><div class="empty">无状态转换记录</div></section>';
    }
    var total = phases.reduce(function (acc, p) { return acc + (p.duration_seconds || 0); }, 0) || 1;
    var bar = '';
    var legend = '';
    phases.forEach(function (p, i) {
      var color = PHASE_COLORS[i % PHASE_COLORS.length];
      var pct = ((p.duration_seconds || 0) / total) * 100;
      if (pct > 0) {
        bar += '<div class="phase-seg" style="width:' + pct.toFixed(2) + '%;background:' + color + '" title="' +
          esc(phaseLabel(p.phase) + ' ' + fmtDur(p.duration_seconds)) + '"></div>';
      }
      legend += '<span><span class="dot" style="background:' + color + '"></span>' +
        esc(phaseLabel(p.phase)) + ' · ' + fmtDur(p.duration_seconds) + '</span>';
    });
    var maxDur = Math.max.apply(null, phases.map(function (p) { return p.duration_seconds || 0; }).concat([1]));
    var rows = phases.map(function (p, i) {
      var color = PHASE_COLORS[i % PHASE_COLORS.length];
      var pct = Math.max(((p.duration_seconds || 0) / maxDur) * 100, 0);
      var note = '';
      if (p.reason && !NORMAL_REASONS[p.reason]) {
        note = '<div class="phase-note" title="' + esc(p.reason) + '">备注：' + esc(reasonLabel(p.reason)) + '</div>';
      }
      return '<tr>' +
        '<td class="phase-cell"><div class="phase-name" title="' + esc(p.phase) + '">' + esc(phaseLabel(p.phase)) + '</div>' + note + '</td>' +
        '<td><div class="dur-cell"><span class="dur-track"><span class="dur-fill" style="width:' + pct.toFixed(1) +
          '%;background:' + color + '"></span></span><span>' + fmtDur(p.duration_seconds) + '</span></div></td>' +
        '<td class="time-cell">' + esc(fmtTime(p.started_at)) + '</td>' +
        '<td class="time-cell">' + esc(fmtTime(p.ended_at)) + '</td>' +
        '<td class="num">' + esc(p.attempt) + '</td></tr>';
    }).join('');
    return '<section class="card"><h2>阶段时间线 <span class="hint">耗时按 transitions 相邻时间戳计算（本地时间）</span></h2>' +
      '<div class="phase-bar">' + bar + '</div>' +
      '<div class="phase-legend">' + legend + '</div>' +
      '<div class="table-wrap"><table class="data phase-table"><thead><tr>' +
      '<th>阶段</th><th>耗时</th><th>开始</th><th>结束</th><th class="num">attempt</th>' +
      '</tr></thead><tbody>' + rows + '</tbody></table></div></section>';
  }

  function renderSearchCard(t) {
    var s = t.search;
    var q = t.quality || {};
    if (!s) {
      return '<section class="card"><h2>质量搜索过程</h2><div class="empty">无搜索数据</div></section>';
    }
    var html = '<section class="card"><h2>质量搜索过程' +
      ' <span class="hint">status=' + esc(s.status || '—') + ' · 耗时 ' + fmtDur(s.elapsed_seconds) +
      (s.unstable_reason ? ' · ' + esc(s.unstable_reason) : '') + '</span></h2>';
    html += '<div class="chips">' +
      '<span class="chip">目标 mean ≥ ' + fmt(s.target_vmaf != null ? s.target_vmaf : q.target_vmaf, 1) + '</span>' +
      '<span class="chip">p5 ≥ ' + fmt(s.p5_minimum != null ? s.p5_minimum : q.p5_minimum, 1) + '</span>' +
      '<span class="chip">选定 Q = ' + fmt(s.selected_quality, 0) + '</span>' +
      '<span class="chip" title="' + esc(JSON.stringify(s.bounds || {})) + '">搜索边界：' + esc(formatBounds(s.bounds)) + '</span>' +
      '</div>';
    html += searchChart(s, q);
    if (s.candidates && s.candidates.length) {
      var rows = s.candidates.map(function (c) {
        return '<tr class="' + (c.selected ? 'selected' : '') + '">' +
          '<td class="num">' + fmt(c.quality_value, 0) + (c.selected ? ' ★' : '') + '</td>' +
          '<td class="num">' + fmt(c.mean_vmaf) + '</td>' +
          '<td class="num">' + fmt(c.p5_vmaf) + '</td>' +
          '<td class="num">' + fmt(c.p1_vmaf) + '</td>' +
          '<td class="num">' + fmt(c.avg_bitrate_kbps, 0) + '</td>' +
          '<td class="num">' + fmtBytes(c.sample_bytes) + '</td>' +
          '<td>' + (c.passed ? '<span class="badge ok">通过</span>' : '<span class="badge fail">未通过</span>') + '</td>' +
          '<td>' + (c.cached ? '<span class="badge info">缓存</span>' : '') + '</td>' +
          '<td>' + esc((c.fail_reasons || []).map(formatFailReason).join(' ')) + '</td>' +
          '<td class="num">' + fmtDur(c.elapsed_seconds) + '</td></tr>';
      }).join('');
      html += '<div class="table-wrap" style="margin-top:10px"><table class="data"><thead><tr>' +
        '<th class="num">Q</th><th class="num">mean</th><th class="num">p5</th><th class="num">p1</th>' +
        '<th class="num">kbps</th><th class="num">编码后样本大小</th><th>结果</th><th></th><th>失败原因</th><th class="num">耗时</th>' +
        '</tr></thead><tbody>' + rows + '</tbody></table></div>';
    }
    (s.notes || []).forEach(function (n) {
      html += '<div class="banner info">' + esc(n) + '</div>';
    });
    html += '</section>';
    return html;
  }

  function searchChart(s, q) {
    var cands = (s.candidates || []).filter(function (c) { return c.quality_value != null; });
    if (cands.length === 0) return '<div class="empty">无搜索候选数据</div>';
    var W = 720, H = 300, pad = { l: 46, r: 18, t: 18, b: 40 };
    var qs = cands.map(function (c) { return c.quality_value; });
    var xmin = Math.min.apply(null, qs), xmax = Math.max.apply(null, qs);
    if (xmin === xmax) { xmin -= 1; xmax += 1; }
    var vmafVals = [];
    cands.forEach(function (c) {
      if (c.mean_vmaf != null) vmafVals.push(c.mean_vmaf);
      if (c.p5_vmaf != null) vmafVals.push(c.p5_vmaf);
    });
    var ymax = 100;
    var yStep = 5;
    var rawMin = vmafVals.length ? Math.min.apply(null, vmafVals) : 85;
    var rangeMin = Math.min(rawMin, 85);
    var ymin = Math.floor(rangeMin / yStep) * yStep;
    if (ymin < 0) ymin = 0;
    var plotW = W - pad.l - pad.r, plotH = H - pad.t - pad.b;
    function x(v) { return pad.l + ((v - xmin) / (xmax - xmin)) * plotW; }
    function y(v) {
      var clamped = Math.max(ymin, Math.min(ymax, v));
      return pad.t + (1 - (clamped - ymin) / (ymax - ymin)) * plotH;
    }
    var out = '<div class="chart-wrap"><svg class="chart" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="搜索候选 VMAF 曲线">';
    for (var g = ymin; g <= ymax + 1e-9; g += yStep) {
      out += '<line class="grid" x1="' + pad.l + '" y1="' + y(g) + '" x2="' + (W - pad.r) + '" y2="' + y(g) + '"/>';
      out += '<text x="' + (pad.l - 8) + '" y="' + (y(g) + 4) + '" text-anchor="end">' + Math.round(g) + '</text>';
    }
    out += '<line class="axis" x1="' + pad.l + '" y1="' + (H - pad.b) + '" x2="' + (W - pad.r) + '" y2="' + (H - pad.b) + '"/>';
    qs.forEach(function (qv) {
      out += '<text x="' + x(qv) + '" y="' + (H - pad.b + 18) + '" text-anchor="middle">Q=' + esc(qv) + '</text>';
    });
    out += '<text x="' + (W / 2) + '" y="' + (H - 4) + '" text-anchor="middle">质量参数 Q</text>';

    var target = s.target_vmaf != null ? s.target_vmaf : q.target_vmaf;
    var p5min = s.p5_minimum != null ? s.p5_minimum : q.p5_minimum;
    if (target != null && target >= ymin && target <= ymax) {
      out += '<line x1="' + pad.l + '" y1="' + y(target) + '" x2="' + (W - pad.r) + '" y2="' + y(target) + '" stroke="#16a34a" stroke-dasharray="5 4" stroke-width="1.2"/>';
      out += '<text x="' + (W - pad.r - 2) + '" y="' + (y(target) - 4) + '" text-anchor="end" fill="#16a34a">目标 mean ' + fmt(target, 1) + '</text>';
    }
    if (p5min != null && p5min >= ymin && p5min <= ymax) {
      out += '<line x1="' + pad.l + '" y1="' + y(p5min) + '" x2="' + (W - pad.r) + '" y2="' + y(p5min) + '" stroke="#d97706" stroke-dasharray="5 4" stroke-width="1.2"/>';
      out += '<text x="' + (W - pad.r - 2) + '" y="' + (y(p5min) - 4) + '" text-anchor="end" fill="#d97706">p5 下限 ' + fmt(p5min, 1) + '</text>';
    }

    function series(key, color, label) {
      var pts = cands.filter(function (c) { return c[key] != null; });
      if (pts.length === 0) return '';
      var poly = pts.map(function (c) { return x(c.quality_value) + ',' + y(c[key]); }).join(' ');
      var res = '<polyline fill="none" stroke="' + color + '" stroke-width="2" points="' + poly + '"/>';
      pts.forEach(function (c) {
        var tip = 'Q=' + c.quality_value + ' ' + label + '=' + fmt(c[key]) +
          ' mean=' + fmt(c.mean_vmaf) + ' p5=' + fmt(c.p5_vmaf) + ' p1=' + fmt(c.p1_vmaf) +
          ' 码率=' + fmt(c.avg_bitrate_kbps, 0) + 'kbps' +
          (c.passed ? ' 通过' : ' 未通过') + (c.cached ? ' (缓存)' : '');
        res += '<circle cx="' + x(c.quality_value) + '" cy="' + y(c[key]) + '" r="' + (c.selected ? 5 : 3.5) + '" fill="' + color + '"><title>' + esc(tip) + '</title></circle>';
        if (c.selected) {
          res += '<circle cx="' + x(c.quality_value) + '" cy="' + y(c[key]) + '" r="8" fill="none" stroke="#1d4ed8" stroke-width="1.5"/>';
        }
      });
      return res;
    }

    out += series('p5_vmaf', '#d97706', 'p5');
    out += series('mean_vmaf', '#2563eb', 'mean');
    out += '</svg></div>';
    out += '<div class="phase-legend"><span><span class="dot" style="background:#2563eb"></span>mean VMAF</span>' +
      '<span><span class="dot" style="background:#d97706"></span>p5 VMAF</span>' +
      '<span>蓝色圆环 = 选定候选；悬停数据点查看码率与明细</span></div>';
    return out;
  }

  function stageCard(title, stage, q) {
    if (!stage) {
      return '<div class="stage-card"><h3>' + esc(title) + ' <span class="badge muted">未执行</span></h3><div class="empty">无结果</div></div>';
    }
    var triggers = (stage.trigger_reasons || []).map(function (r) {
      return '<span class="chip" title="' + esc(r) + '">' + esc(translateTriggerReason(r)) + '</span>';
    }).join('');
    return '<div class="stage-card"><h3>' + esc(title) + ' ' +
      (stage.passed ? '<span class="badge ok">通过</span>' : '<span class="badge fail">未通过</span>') +
      ' <span class="hint">n_subsample=' + esc(stage.n_subsample) + ' · ' + fmtDur(stage.elapsed_seconds) + '</span></h3>' +
      '<div class="kv-grid">' +
      kv('mean VMAF', fmt(stage.mean_vmaf) + ' / ' + fmt(q.target_vmaf, 1)) +
      kv('p5 VMAF', fmt(stage.p5_vmaf) + ' / ' + fmt(q.p5_minimum, 1)) +
      kv('p1 VMAF', fmt(stage.p1_vmaf)) +
      kv('参与评分帧数', esc(fmtInt(stage.frame_count))) +
      kv('与搜索差值', fmt(stage.search_verify_diff)) +
      kv('本阶段异常数', esc(stage.anomaly_count)) +
      '</div>' +
      (triggers ? '<div class="chips" style="margin-top:8px">' + triggers + '</div>' : '') +
      (stage.notes || []).map(function (n) { return '<div class="banner info">' + esc(n) + '</div>'; }).join('') +
      '</div>';
  }

  function renderVerificationCard(t) {
    var q = t.quality || {};
    var ver = t.verification;
    var exp = t.expanded;
    var stage = state.segmentStage === 'expanded' ? exp : ver;
    if (!stage) stage = ver || exp;
    var tabs = '';
    if (ver || exp) {
      tabs = '<span class="stage-tabs">' +
        '<button data-stage="verification" class="' + (stage === ver ? 'active' : '') + '">独立验证</button>' +
        '<button data-stage="expanded" class="' + (stage === exp ? 'active' : '') + '">扩抽验证</button>' +
        '</span>';
    }
    return '<section class="card"><h2>独立验证对比 ' + tabs + '</h2>' +
      '<div class="two-col">' +
      stageCard('独立验证', ver, q) +
      stageCard('扩抽验证', exp, q) +
      '</div>' +
      '<h2 style="margin-top:14px">逐段 VMAF <span class="hint">' + esc(stage && stage.stage ? stageLabel(stage.stage) : '') + ' · 柱子颜色按阈值着色</span></h2>' +
      segmentsChart(stage, q) +
      '</section>';
  }

  function segmentsChart(stage, q) {
    if (!stage || !stage.segments || stage.segments.length === 0) {
      return '<div class="empty">该阶段没有逐段结果</div>';
    }
    var segs = stage.segments;
    var vals = segs.map(function (s) { return s.mean_vmaf; }).filter(function (v) { return v != null; });
    if (vals.length === 0) return '<div class="empty">逐段结果缺少 VMAF 数值</div>';
    var target = q.target_vmaf, p5min = q.p5_minimum;
    var lo = Math.min.apply(null, vals.concat(p5min != null ? [p5min] : [], target != null ? [target] : []));
    var ymin = Math.max(0, Math.floor(lo - 5));
    var W = 720, H = 230, pad = { l: 42, r: 14, t: 16, b: 34 };
    var plotW = W - pad.l - pad.r, plotH = H - pad.t - pad.b;
    function y(v) { return pad.t + (1 - (v - ymin) / (100 - ymin)) * plotH; }
    var step = (100 - ymin) / 5;
    var out = '<div class="chart-wrap"><svg class="chart" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="逐段 VMAF 柱状图">';
    for (var i = 0; i <= 5; i++) {
      var gv = ymin + step * i;
      out += '<line class="grid" x1="' + pad.l + '" y1="' + y(gv) + '" x2="' + (W - pad.r) + '" y2="' + y(gv) + '"/>';
      out += '<text x="' + (pad.l - 6) + '" y="' + (y(gv) + 4) + '" text-anchor="end">' + gv.toFixed(0) + '</text>';
    }
    var slot = plotW / segs.length;
    var barW = Math.max(2, slot * 0.72);
    segs.forEach(function (seg, idx) {
      if (seg.mean_vmaf == null) return;
      var cls = vmafCls(seg.mean_vmaf, target, p5min);
      var color = cls === 'ok' ? '#16a34a' : cls === 'warn' ? '#d97706' : '#dc2626';
      var bx = pad.l + slot * idx + (slot - barW) / 2;
      var by = y(seg.mean_vmaf);
      var tip = '段#' + seg.index + ' 起点 ' + fmt(seg.start, 2) + 's mean=' + fmt(seg.mean_vmaf) +
        ' p5=' + fmt(seg.p5_vmaf) + ' p1=' + fmt(seg.p1_vmaf) + ' 帧数=' + fmtInt(seg.frame_count);
      out += '<rect x="' + bx.toFixed(2) + '" y="' + by.toFixed(2) + '" width="' + barW.toFixed(2) +
        '" height="' + Math.max(0, H - pad.b - by).toFixed(2) + '" fill="' + color + '" rx="1.5"><title>' + esc(tip) + '</title></rect>';
    });
    if (target != null) {
      out += '<line x1="' + pad.l + '" y1="' + y(target) + '" x2="' + (W - pad.r) + '" y2="' + y(target) + '" stroke="#16a34a" stroke-dasharray="5 4"/>';
    }
    if (p5min != null) {
      out += '<line x1="' + pad.l + '" y1="' + y(p5min) + '" x2="' + (W - pad.r) + '" y2="' + y(p5min) + '" stroke="#d97706" stroke-dasharray="5 4"/>';
    }
    out += '<line class="axis" x1="' + pad.l + '" y1="' + (H - pad.b) + '" x2="' + (W - pad.r) + '" y2="' + (H - pad.b) + '"/>';
    out += '<text x="' + (W / 2) + '" y="' + (H - 4) + '" text-anchor="middle">片段序号（按时间顺序）</text>';
    out += '</svg></div>';
    return out;
  }

  function renderAnomalyCard(t) {
    var a = t.anomalies || { total: 0, groups: [], items: [] };
    var html = '<section class="card"><h2>异常清单 <span class="hint">共 ' + esc(a.total) + ' 条 · 来自抽样，不代表全片定位</span></h2>';
    if (!a.items || a.items.length === 0) {
      return html + '<div class="empty">无异常记录</div></section>';
    }
    html += '<div class="chips">' + (a.groups || []).map(function (g) {
      return '<span class="chip" title="' + esc(g.stage + ' · ' + g.code) + '">' +
        esc(stageLabel(g.stage)) + ' · ' + esc(verifyReasonLabel(g.code)) + ' × ' + esc(g.count) + '</span>';
    }).join('') + '</div>';
    var rows = a.items.map(function (it) {
      return '<tr><td title="' + esc(it.stage) + '">' + esc(stageLabel(it.stage)) + '</td>' +
        '<td class="num">' + esc(it.segment_index) + '</td>' +
        '<td class="num">' + fmt(it.start, 2) + '</td><td class="num">' + fmt(it.duration, 2) + '</td>' +
        '<td class="num">' + fmt(it.mean_vmaf) + '</td><td class="num">' + fmt(it.p5_vmaf) + '</td>' +
        '<td class="num">' + fmt(it.p1_vmaf) + '</td>' +
        '<td title="' + esc(it.reason) + '">' + esc(translateAnomalyReason(it.reason)) + '</td>' +
        '<td class="num">' + esc(it.n_subsample) + '</td></tr>';
    }).join('');
    html += '<div class="table-wrap"><table class="data"><thead><tr>' +
      '<th>阶段</th><th class="num">片段</th><th class="num">起点(s)</th><th class="num">时长(s)</th>' +
      '<th class="num">mean</th><th class="num">p5</th><th class="num">p1</th><th>原因</th><th class="num">subsample</th>' +
      '</tr></thead><tbody>' + rows + '</tbody></table></div></section>';
    return html;
  }

  function renderOutputCard(t) {
    var ov = t.output_validation;
    if (!ov) {
      return '<section class="card"><h2>编码与输出校验</h2><div class="empty">无输出校验记录</div></section>';
    }
    var checks = Object.keys(ov.checks || {}).map(function (key) {
      var ok = ov.checks[key];
      return '<div class="check ' + (ok ? 'ok' : 'fail') + '"><span>' + esc(key) + '</span><span>' + (ok ? '✓' : '✗') + '</span></div>';
    }).join('');
    var decodeRows = (ov.decode_checks || []).map(function (d) {
      return '<tr><td class="num">' + fmt(d.position, 2) + '</td><td class="num">' + fmt(d.timestamp_seconds, 3) + '</td>' +
        '<td>' + (d.ok ? '<span class="badge ok">通过</span>' : '<span class="badge fail">失败</span>') + '</td>' +
        '<td class="num">' + esc(d.returncode == null ? '—' : d.returncode) + '</td>' +
        '<td>' + esc((d.warnings || []).join('; ')) + '</td></tr>';
    }).join('');
    var html = '<section class="card"><h2>编码与输出校验 ' +
      (ov.checks_ok ? '<span class="badge ok">全部通过</span>' : '<span class="badge fail">存在失败项</span>') +
      ' <span class="hint">output_verified=' + esc(ov.verified) + '</span></h2>';
    html += '<div class="kv-grid">' +
      kv('编码器预检', esc(JSON.stringify(ov.preflight || {}))) +
      kv('原子提交', esc(JSON.stringify(ov.commit || {}))) +
      kv('时长差(s)', fmt(ov.duration_diff_seconds, 4)) +
      kv('satisfiable', esc(ov.satisfiable == null ? '—' : ov.satisfiable)) +
      '</div>';
    html += '<h2 style="margin-top:12px">完整性检查</h2><div class="check-grid">' + checks + '</div>';
    if (ov.failures && ov.failures.length) {
      html += '<div class="banner fail">失败项：' + esc(ov.failures.join('；')) + '</div>';
    }
    if (decodeRows) {
      html += '<h2 style="margin-top:12px">解码检查</h2><div class="table-wrap"><table class="data"><thead><tr>' +
        '<th class="num">位置比例</th><th class="num">时间戳(s)</th><th>结果</th><th class="num">returncode</th><th>警告</th>' +
        '</tr></thead><tbody>' + decodeRows + '</tbody></table></div>';
    }
    html += '</section>';
    return html;
  }

  function shellQuote(args) {
    return args.map(function (a) {
      var s = String(a);
      if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(s)) return s;
      return "'" + s.replace(/'/g, "'\\''") + "'";
    }).join(' ');
  }

  function renderCommandCard(t) {
    var cmds = (t.commands && t.commands.full_encode) || [];
    var html = '<section class="card"><h2>命令面板 <span class="hint">正式编码命令来自 full_encode_command</span>' +
      (cmds.length ? ' <button class="copy-btn" id="copy-full-cmd">复制命令</button>' : '') + '</h2>';
    if (cmds.length === 0) {
      html += '<div class="empty">无正式编码命令记录</div>';
    } else {
      html += '<pre class="code" id="full-cmd">' + esc(shellQuote(cmds)) + '</pre>';
    }
    var decodeCmds = ((t.output_validation && t.output_validation.decode_checks) || [])
      .filter(function (d) { return d.command && d.command.length; });
    if (decodeCmds.length) {
      html += '<details class="raw" style="margin-top:10px"><summary>解码检查命令（' + decodeCmds.length + ' 条）</summary>' +
        decodeCmds.map(function (d) {
          return '<pre class="code" style="margin-top:6px">' + esc(shellQuote(d.command)) + '</pre>';
        }).join('') + '</details>';
    }
    html += '</section>';
    return html;
  }

  function renderRawCard(t) {
    return '<section class="card"><h2>原始数据</h2>' +
      '<details class="raw"><summary>展开原始任务 JSON（' + esc(t.task_id) + '）</summary>' +
      '<pre class="code">' + esc(JSON.stringify(t.raw, null, 2)) + '</pre></details></section>';
  }

  function renderDetail() {
    var t = currentTask();
    var html = renderHeaderCard(t) + renderKpiCard(t) + renderPhaseCard(t) +
      renderSearchCard(t) + renderVerificationCard(t) + renderAnomalyCard(t) +
      renderOutputCard(t) + renderCommandCard(t) + renderRawCard(t);
    var detail = document.getElementById('detail');
    detail.innerHTML = html;

    detail.querySelectorAll('.stage-tabs button').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.segmentStage = btn.getAttribute('data-stage');
        renderDetail();
      });
    });
    var copyBtn = document.getElementById('copy-full-cmd');
    if (copyBtn) {
      copyBtn.addEventListener('click', function () {
        var text = document.getElementById('full-cmd').textContent;
        var done = function () {
          copyBtn.textContent = '已复制';
          setTimeout(function () { copyBtn.textContent = '复制命令'; }, 1200);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(done, done);
        } else {
          done();
        }
      });
    }
  }

  function renderSidebarAndDetail() {
    document.getElementById('task-list').innerHTML = renderSidebar();
    document.querySelectorAll('.task-item').forEach(function (el) {
      el.addEventListener('click', function () {
        state.taskId = el.getAttribute('data-id');
        state.segmentStage = null;
        window.location.hash = 'task=' + encodeURIComponent(state.taskId);
        renderSidebarAndDetail();
      });
    });
    renderDetail();
  }

  // ---------- 初始化 ----------

  app.innerHTML =
    '<header class="topbar">' +
      '<div><h1>avenc 任务分析</h1>' +
      '<div class="sub">生成时间 ' + esc(fmtTime(DATA.generated_at)) + ' · 数据来自任务状态 JSON · 只读离线视图</div></div>' +
      '<div class="kpi-row" id="summary-kpis">' + renderSummary() + '</div>' +
    '</header>' +
    '<div class="layout">' +
      '<aside class="sidebar">' +
        '<div class="sidebar-tools">' +
          '<input id="kw" type="search" placeholder="搜索文件名 / task_id">' +
          '<select id="status-filter">' +
            '<option value="all">全部状态</option>' +
            '<option value="completed">已完成</option>' +
            '<option value="completed_with_warnings">带告警完成</option>' +
            '<option value="failed">失败</option>' +
            '<option value="other">其他终态</option>' +
          '</select>' +
        '</div>' +
        '<div id="task-list" style="display:flex;flex-direction:column;gap:8px"></div>' +
      '</aside>' +
      '<main class="detail" id="detail"></main>' +
    '</div>';

  document.getElementById('kw').addEventListener('input', function (e) {
    state.keyword = e.target.value;
    renderSidebarAndDetail();
  });
  document.getElementById('status-filter').addEventListener('change', function (e) {
    state.statusFilter = e.target.value;
    renderSidebarAndDetail();
  });
  window.addEventListener('hashchange', function () {
    var id = initialTaskId();
    if (id !== state.taskId) {
      state.taskId = id;
      renderSidebarAndDetail();
    }
  });

  renderSidebarAndDetail();
})();
