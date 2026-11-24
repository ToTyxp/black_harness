/**
 * Blackbox atlas shared by the BBX Control sidecar, pane and standalone export.
 * Keep the implementation inside bbxAtlasModule so exportHtml can embed it.
 */
function bbxAtlasModule() {
  const svgNS = 'http://www.w3.org/2000/svg';
  const mounts = new WeakMap();
  let nextMarkerId = 0;

  const css = `
    .bbx-atlas, .bbx-atlas * { box-sizing: border-box; }
    .bbx-atlas {
      min-width: 0; padding: 10px 12px; border: 1px solid var(--border);
      border-radius: 8px; background: var(--card); color: var(--foreground);
      font-size: 12px; line-height: 1.35;
    }
    .bbx-atlas-header {
      display: flex; align-items: center; justify-content: space-between; gap: 6px 8px;
      margin-bottom: 6px; color: var(--muted-foreground);
    }
    .bbx-atlas-legend { display: flex; flex-wrap: wrap; gap: 4px 12px; }
    .bbx-atlas-legend > span, .bbx-atlas-goal { display: inline-flex; align-items: center; gap: 4px; }
    .bbx-atlas-line { width: 12px; height: 2px; border-radius: 2px; }
    .bbx-atlas-dot { width: 6px; height: 6px; border-radius: 50%; flex: none; }
    .bbx-atlas-down, .bbx-atlas-squad { background: var(--primary); }
    .bbx-atlas-up, .bbx-atlas-hot { background: var(--success); }
    .bbx-atlas-outline { width: 14px; height: 10px; border-radius: 2px; border: 1px dashed; }
    .bbx-atlas button { cursor: pointer; font: inherit; }
    .bbx-atlas-export {
      margin-left: auto; padding: 2px 6px; border: 1px solid var(--border);
      border-radius: 4px; background: var(--card); color: var(--muted-foreground);
    }
    .bbx-atlas-export:hover { color: var(--foreground); }
    .bbx-atlas-stage { position: relative; padding: 8px 0; }
    .bbx-atlas-lanes, .bbx-atlas-wires { position: absolute; inset: 0; pointer-events: none; }
    .bbx-atlas-lanes { z-index: 0; }
    .bbx-atlas-lane {
      position: absolute; inset-inline: 0; border-radius: 8px;
      background: color-mix(in srgb, var(--secondary) 65%, transparent);
      border: 1px solid color-mix(in srgb, var(--border) 70%, transparent);
    }
    .bbx-atlas-wires { z-index: 10; width: 100%; height: 100%; overflow: visible; }
    .bbx-atlas-layers { position: relative; z-index: 20; display: flex; flex-direction: column; }
    .bbx-atlas-row { display: flex; align-items: center; gap: 10px; padding: 8px 10px; }
    .bbx-atlas-layer-label {
      width: 28px; flex: none; line-height: 1.25; font-weight: 600; word-break: break-all;
      color: var(--muted-foreground);
    }
    .bbx-atlas-layer-label.named { color: var(--foreground); }
    .bbx-atlas-wrap { display: flex; flex: 1; min-width: 0; flex-wrap: wrap; justify-content: space-evenly; gap: 8px 24px; }
    .bbx-atlas-narrow .bbx-atlas-wrap { justify-content: flex-start; column-gap: 16px; }
    .bbx-atlas .bbx-atlas-pill {
      display: flex; flex: 0 0 auto; flex-direction: column; gap: 2px;
      min-width: 84px; max-width: min(200px, 100%); padding: 6px 10px;
      border-radius: 7px; border: 1px solid var(--border); background: var(--card);
      text-align: left; color: var(--foreground);
      transition: opacity .16s ease, border-color .16s ease, box-shadow .16s ease;
    }
    .bbx-atlas-narrow .bbx-atlas-pill { padding-inline: 8px; }
    .bbx-atlas .bbx-atlas-pill:hover, .bbx-atlas .bbx-atlas-pill.unmapped { border-color: var(--muted-foreground); }
    .bbx-atlas-pill.unmapped { border-style: dashed; }
    .bbx-atlas .bbx-atlas-pill.focus {
      border-color: var(--primary); color: var(--primary);
      box-shadow: 0 0 0 3px color-mix(in srgb, var(--primary) 22%, transparent);
    }
    .bbx-atlas-pill.dim { opacity: .45; }
    .bbx-atlas-pill.far { opacity: .82; }
    .bbx-atlas-pulse { animation: bbx-atlas-breathe 1.8s ease-in-out infinite; }
    @keyframes bbx-atlas-breathe {
      0%, 100% { box-shadow: 0 0 0 0 transparent; }
      50% { box-shadow: 0 0 0 4px color-mix(in srgb, var(--primary) 30%, transparent); }
    }
    .bbx-atlas-flow { stroke-dasharray: 6 3; animation: bbx-atlas-flow .7s linear infinite; }
    @keyframes bbx-atlas-flow { to { stroke-dashoffset: -18; } }
    @media (prefers-reduced-motion: reduce) {
      .bbx-atlas-pulse, .bbx-atlas-flow { animation: none; }
      .bbx-atlas .bbx-atlas-pill { transition: none; }
    }
    .bbx-atlas-name {
      font: 600 13px/1.25 -apple-system, BlinkMacSystemFont, "SF Pro Text", Inter, "PingFang SC", sans-serif;
      letter-spacing: -.01em;
    }
    .bbx-atlas-sub { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
    .bbx-atlas-tag { color: var(--muted-foreground); font-size: 12px; line-height: 1.2; min-height: 1.2em; }
    .bbx-atlas-marks { display: flex; flex: none; gap: 4px; }
    .bbx-atlas-clip { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .bbx-atlas-standalone {
      display: flex; flex-direction: column; gap: 6px; padding: 8px 10px;
      border: 1px solid var(--border); border-radius: 8px; background: var(--secondary);
    }
    .bbx-atlas-standalone-title { color: var(--muted-foreground); font-weight: 600; }
    .bbx-atlas-standalone-pills { display: flex; flex-wrap: wrap; gap: 6px 8px; }
    .bbx-atlas-hud { margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); }
    .bbx-atlas-summary, .bbx-atlas-empty, .bbx-atlas-meta { color: var(--muted-foreground); }
    .bbx-atlas-details { display: flex; justify-content: space-between; align-items: baseline; gap: 4px 12px; }
    .bbx-atlas-meta { display: flex; gap: 4px; max-width: 55%; white-space: nowrap; }
    .bbx-atlas-meta, .bbx-atlas-focus-name { font-family: ui-monospace, monospace; }
    .bbx-atlas-focus-name { color: var(--primary); font-weight: 600; margin-right: 8px; }
    .bbx-atlas-goal { display: flex; margin-top: 4px; gap: 6px; color: var(--primary); }
  `;

  function trace(graph, id) {
    const result = { up: new Map(), down: new Map(), upE: new Map(), downE: new Map() };
    if (!graph?.nodes.some((node) => node.id === id)) return result;
    const outgoing = new Map();
    const incoming = new Map();
    graph.edges.forEach(({ from, to }, index) => {
      if (!outgoing.has(from)) outgoing.set(from, []);
      if (!incoming.has(to)) incoming.set(to, []);
      outgoing.get(from).push([to, index]);
      incoming.get(to).push([from, index]);
    });
    function visit(adjacency, distances, hops) {
      const queue = [id];
      distances.set(id, 0);
      for (let i = 0; i < queue.length; i++) {
        const node = queue[i];
        const hop = distances.get(node) + 1;
        for (const [neighbor, edge] of adjacency.get(node) || []) {
          hops.set(edge, hop);
          if (!distances.has(neighbor)) {
            distances.set(neighbor, hop);
            queue.push(neighbor);
          }
        }
      }
    }
    visit(outgoing, result.down, result.downE);
    visit(incoming, result.up, result.upE);
    return result;
  }

  function layerIndex(graph) {
    return new Map(graph.layers.map((layer, index) => [layer.id, index]));
  }

  function corridorCounts(graph) {
    const layers = layerIndex(graph);
    const nodeLayers = new Map(graph.nodes.map((node) => [node.id, layers.get(node.layer)]));
    const counts = Array(Math.max(0, layers.size - 1)).fill(0);
    for (const { from, to } of graph.edges) {
      const a = nodeLayers.get(from);
      const b = nodeLayers.get(to);
      for (let i = Math.min(a, b); i < Math.max(a, b); i++) counts[i]++;
    }
    return counts;
  }

  function partitionStage(graph) {
    if (!graph.edges.length) return { stageGraph: graph, standalone: [] };
    const connected = new Set(graph.edges.flatMap(({ from, to }) => [from, to]));
    const wired = [];
    const standalone = [];
    for (const node of graph.nodes) {
      (connected.has(node.id) ? wired : standalone).push(node);
    }
    if (!wired.length || !standalone.length) return { stageGraph: graph, standalone: [] };

    const visible = new Set(wired.map((node) => node.layer));
    const layers = graph.layers.filter((layer) => visible.has(layer.id));
    return { stageGraph: { layers, nodes: wired, edges: graph.edges }, standalone };
  }

  function roundedPath(points) {
    const distinct = [points[0]];
    for (const [x, y] of points) {
      const [lastX, lastY] = distinct[distinct.length - 1];
      if (Math.hypot(x - lastX, y - lastY) > 0.5) distinct.push([x, y]);
    }
    const coords = (p) => p.map((v) => v.toFixed(1)).join(' ');
    let path = 'M ' + coords(distinct[0]);
    for (let i = 1; i < distinct.length - 1; i++) {
      const [a, b, c] = distinct.slice(i - 1, i + 2);
      const before = Math.hypot(b[0] - a[0], b[1] - a[1]);
      const after = Math.hypot(c[0] - b[0], c[1] - b[1]);
      const radius = Math.min(6, before / 2, after / 2);
      const entry = b.map((v, axis) => v + (a[axis] - v) * radius / before);
      const exit = b.map((v, axis) => v + (c[axis] - v) * radius / after);
      path += ` L ${coords(entry)} Q ${coords(b)} ${coords(exit)}`;
    }
    return path + ' L ' + coords(distinct[distinct.length - 1]);
  }

  function gaps(boxes, left, right) {
    const result = [];
    let occupied = left;
    for (const box of [...boxes].sort((a, b) => a.left - b.left)) {
      if (box.left - occupied >= 6) result.push((occupied + box.left) / 2);
      occupied = Math.max(occupied, box.right);
    }
    if (right - occupied >= 6) result.push((occupied + right) / 2);
    return result;
  }

  function routeEdges(graph, rows, boxes, width) {
    const ports = new Map([...boxes.values()].map((box) => [box, { top: [], bottom: [] }]));
    const corridors = rows.slice(1).map(() => []);
    const edges = graph.edges.map(({ from, to }) => {
      const start = boxes.get(from);
      const end = boxes.get(to);
      if (!start || !end) return null;
      const edge = { start, end, startX: start.cx, endX: end.cx, tracks: [] };
      if (start.layer !== end.layer) {
        const down = start.layer < end.layer;
        ports.get(start)[down ? 'bottom' : 'top'].push({ edge, port: 'startX', peer: end.cx });
        ports.get(end)[down ? 'top' : 'bottom'].push({ edge, port: 'endX', peer: start.cx });
        for (let c = Math.min(start.layer, end.layer); c < Math.max(start.layer, end.layer); c++) {
          corridors[c].push(edge);
        }
      }
      return edge;
    });

    for (const [box, sides] of ports) {
      for (const side of Object.values(sides)) {
        side.sort((a, b) => a.peer - b.peer);
        const step = Math.min(10, (box.right - box.left - 16) / side.length);
        side.forEach(({ edge, port }, index) => {
          edge[port] = box.cx + (index - (side.length - 1) / 2) * step;
        });
      }
    }

    corridors.forEach((edgesInCorridor, c) => {
      edgesInCorridor.sort((a, b) => a.startX + a.endX - b.startX - b.endX);
      const top = rows[c].bottom + 6;
      const height = rows[c + 1].top - top - 6;
      edgesInCorridor.forEach((edge, i) => {
        edge.tracks[c] = top + (i + 0.5) * height / edgesInCorridor.length;
      });
    });

    const gutters = rows.map((row) => {
      const available = gaps(row.boxes, row.wrapLeft, width);
      return available.length ? available : [width - 4];
    });
    const nearest = (choices, x) => choices.reduce((best, candidate) =>
      Math.abs(candidate - x) < Math.abs(best - x) ? candidate : best);

    // A port blocked by another flex line turns between the lines into a clear gutter.
    function terminal(box, x, below, arriving) {
      const sign = below ? 1 : -1;
      const y = below ? box.bottom : box.top;
      const end = [x, y + (arriving ? sign : 0)];
      const blocked = rows[box.layer].boxes.some((peer) =>
        peer !== box && peer.left - 4 < x && x < peer.right + 4 &&
        (below ? peer.top >= y : peer.bottom <= y));
      if (!blocked) return [end];
      return [end, [x, y + sign * 4], [nearest(gutters[box.layer], x), y + sign * 4]];
    }

    function sameLayer(a, b) {
      if (a === b) {
        const x = a.right + 4;
        const y = a.top - 4;
        return [[a.right, a.cy], [x, a.cy], [x, y], [a.cx, y], [a.cx, a.top - 1]];
      }
      if (Math.abs(a.cy - b.cy) < 1) {
        const left = a.cx < b.cx;
        const between = rows[a.layer].boxes.some((box) =>
          Math.abs(box.cy - a.cy) < 1 && Math.min(a.cx, b.cx) < box.cx && box.cx < Math.max(a.cx, b.cx));
        if (!between) {
          return [[left ? a.right : a.left, a.cy], [left ? b.left - 1 : b.right + 1, b.cy]];
        }
        const y = a.top - 4;
        return [[a.cx, a.top], [a.cx, y], [b.cx, y], [b.cx, b.top - 1]];
      }
      const down = a.cy < b.cy;
      const exit = down ? a.bottom : a.top;
      const entry = down ? b.top : b.bottom;
      const sign = down ? 1 : -1;
      const exitTrack = exit + sign * 4;
      const entryTrack = entry - sign * 4;
      const gutter = nearest(gutters[a.layer], (a.cx + b.cx) / 2);
      return [[a.cx, exit], [a.cx, exitTrack], [gutter, exitTrack],
        [gutter, entryTrack], [b.cx, entryTrack], [b.cx, entry - sign]];
    }

    function acrossLayers({ start, end, startX, endX, tracks }, index) {
      const down = start.layer < end.layer;
      const step = down ? 1 : -1;
      const first = terminal(start, startX, down, false);
      const last = terminal(end, endX, !down, true).reverse();
      const originX = first[first.length - 1][0];
      const destinationX = last[0][0];
      let x = originX;
      for (let layer = start.layer; layer !== end.layer; layer += step) {
        const next = layer + step;
        const y = tracks[Math.min(layer, next)];
        first.push([x, y]);
        x = destinationX;
        if (next !== end.layer) {
          const progress = (next - start.layer) / (end.layer - start.layer);
          const ideal = originX + (destinationX - originX) * progress;
          x = nearest(gutters[next], ideal) + ((index % 3) - 1) * 2;
        }
        first.push([x, y]);
      }
      return first.concat(last);
    }

    return edges.flatMap((edge, index) => {
      if (!edge) return [];
      const points = edge.start.layer === edge.end.layer
        ? sameLayer(edge.start, edge.end) : acrossLayers(edge, index);
      return [{ index, path: roundedPath(points), start: points[0] }];
    });
  }

  const edgeStyle = {
    base: { color: 'var(--muted-foreground)', arrow: 7, opacity: .65 },
    faint: { color: 'var(--muted-foreground)', arrow: 6, opacity: .2 },
    up: { color: 'var(--success)', arrow: 8, opacity: 1 },
    down: { color: 'var(--primary)', arrow: 8, opacity: 1 },
  };

  function render(root, graph, { onExport } = {}) {
    const previous = mounts.get(root);
    previous?.cleanup();
    mounts.delete(root);
    const doc = root.ownerDocument;
    const view = doc.defaultView;
    const el = (tag, cls, value) => {
      const node = doc.createElement(tag);
      node.className = cls;
      if (value !== undefined) node.textContent = value;
      return node;
    };
    const svg = (tag, attrs) => {
      const node = doc.createElementNS(svgNS, tag);
      for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
      return node;
    };
    const mark = (kind, pulse = false) =>
      el('span', `bbx-atlas-dot bbx-atlas-${kind}${pulse ? ' bbx-atlas-pulse' : ''}`);

    const nodes = graph?.nodes || [];
    const sourceMode = graph?.source_mode || 'hybrid';
    const isCodeOnly = sourceMode === 'code_only';
    const isDocOnly = sourceMode === 'doc_only';
    const isHybrid = !isCodeOnly && !isDocOnly;
    const shownUnmapped = nodes.filter((node) => node.unmapped).length;
    const shownRegistered = nodes.length - shownUnmapped;
    const registeredCount = Number.isInteger(graph?.registered_count) ? graph.registered_count : shownRegistered;
    const unmappedCount = Number.isInteger(graph?.unmapped_count) ? graph.unmapped_count : shownUnmapped;

    const style = doc.createElement('style');
    style.textContent = css;
    const shell = el('div', 'bbx-atlas');
    root.replaceChildren(style, shell);
    const header = el('div', 'bbx-atlas-header');
    if (nodes.length) {
      const legend = el('div', 'bbx-atlas-legend');
      const keys = [
        ['上游', el('i', 'bbx-atlas-line bbx-atlas-up')],
        ['下游', el('i', 'bbx-atlas-line bbx-atlas-down')],
        ['近期改动', mark('hot')],
        ['编队在途', mark('squad', true)],
      ];
      if (isHybrid && unmappedCount > 0) keys.push(['未登记', el('i', 'bbx-atlas-outline')]);
      for (const [label, symbol] of keys) {
        const item = doc.createElement('span');
        item.append(symbol, label);
        legend.append(item);
      }
      header.append(legend);
    }
    if (onExport) {
      const button = el('button', 'bbx-atlas-export', '↗');
      button.type = 'button';
      button.title = '下载独立黑盒地图';
      button.setAttribute('aria-label', button.title);
      button.addEventListener('click', (event) => {
        event.stopPropagation();
        onExport();
      });
      header.append(button);
    }
    if (header.childElementCount) shell.append(header);
    if (!nodes.length) {
      shell.append(el('div', 'bbx-atlas-empty', '当前仓库没有可识别的代码模块'));
      return;
    }

    const { stageGraph, standalone } = partitionStage(graph);
    const stage = el('div', 'bbx-atlas-stage');
    const lanes = el('div', 'bbx-atlas-lanes');
    const wires = svg('svg', { class: 'bbx-atlas-wires', 'aria-hidden': 'true' });
    const defs = svg('defs', {});
    const lines = svg('g', {});
    wires.append(defs, lines);
    const markerPrefix = 'bbx-atlas-marker-' + ++nextMarkerId + '-';
    for (const [type, style] of Object.entries(edgeStyle)) {
      const marker = svg('marker', {
        id: markerPrefix + type, viewBox: '0 0 10 10', refX: 9, refY: 5,
        markerUnits: 'userSpaceOnUse', markerWidth: style.arrow, markerHeight: style.arrow, orient: 'auto',
      });
      marker.append(svg('path', {
        d: 'M0 1.5 L9 5 L0 8.5 Z', fill: style.color, 'fill-opacity': style.opacity,
      }));
      defs.append(marker);
    }
    const layers = el('div', 'bbx-atlas-layers');
    const hud = el('div', 'bbx-atlas-hud');
    stage.append(lanes, wires, layers);
    shell.append(stage);

    const byId = new Map(nodes.map((node) => [node.id, node]));
    const pills = new Map();
    const indices = layerIndex(stageGraph);
    const counts = corridorCounts(stageGraph);
    const rows = stageGraph.layers.map((layer, i) => {
      const row = el('div', 'bbx-atlas-row');
      if (i > 0) row.style.marginTop = Math.max(30, 12 + 5 * counts[i - 1]) + 'px';
      const label = el('div', `bbx-atlas-layer-label${layer.ai_named ? ' named' : ''}`, layer.label);
      if (layer.why) label.title = layer.why;
      const wrap = el('div', 'bbx-atlas-wrap');
      const lane = el('div', 'bbx-atlas-lane');
      row.append(label, wrap);
      layers.append(row);
      lanes.append(lane);
      return { row, wrap, lane };
    });
    let hovered = null;
    let routes = [];
    let frame = 0;
    let observer;
    const mount = {
      selected: byId.has(previous?.selected) ? previous.selected : null,
      cleanup() {
        observer?.disconnect();
        if (frame) view.cancelAnimationFrame(frame);
      },
    };
    mounts.set(root, mount);

    for (const node of nodes) {
      const pill = el('button', 'bbx-atlas-pill');
      pill.type = 'button';
      const tag = isCodeOnly && (!node.tag || node.tag === '未登记') ? '自动发现' : node.tag;
      const unmapped = isHybrid && node.unmapped;
      pill.title = tag && tag !== node.label ? `${node.label} · ${tag}` : node.label;
      pill.classList.toggle('unmapped', unmapped);
      pill.classList.toggle('bbx-atlas-pulse', Boolean(node.active_goal));
      const sub = el('span', 'bbx-atlas-sub');
      const tagText = unmapped ? (tag && tag !== '未登记' ? `${tag} · 未登记` : '未登记') : tag;
      sub.append(el('span', 'bbx-atlas-tag bbx-atlas-clip', tagText));
      if (node.active_goal || node.hot) {
        const marks = el('span', 'bbx-atlas-marks');
        if (node.active_goal) marks.append(mark('squad'));
        if (node.hot) marks.append(mark('hot'));
        sub.append(marks);
      }
      pill.append(el('span', 'bbx-atlas-name bbx-atlas-clip', node.label), sub);
      pill.addEventListener('mouseenter', () => { hovered = node.id; apply(); });
      pill.addEventListener('mouseleave', () => { hovered = null; apply(); });
      pill.addEventListener('click', (event) => {
        event.stopPropagation();
        mount.selected = mount.selected === node.id ? null : node.id;
        apply();
      });
      pills.set(node.id, pill);
    }

    for (const { id, layer } of stageGraph.nodes) {
      rows[indices.get(layer)].wrap.append(pills.get(id));
    }
    if (standalone.length) {
      const section = el('div', 'bbx-atlas-standalone');
      const title = el('div', 'bbx-atlas-standalone-title', `独立模块 · ${standalone.length} 个（无静态调用连线）`);
      const list = el('div', 'bbx-atlas-standalone-pills');
      for (const { id } of standalone) list.append(pills.get(id));
      section.append(title, list);
      shell.append(section);
    }
    shell.append(hud);

    const visibleLayers = rows.length;
    let summary;
    let showNodeCount;
    if (isCodeOnly) {
      const discoveredCount = unmappedCount || byId.size;
      summary = `${visibleLayers} 层 · 自动发现 ${discoveredCount} 个 · ${graph.edges.length} 条连线 · 未读取到模块登记`;
      showNodeCount = discoveredCount > byId.size;
    } else if (isDocOnly) {
      summary = `${visibleLayers} 层 · 已登记 ${registeredCount} 个 · 仅文档视图`;
      showNodeCount = registeredCount > byId.size;
    } else {
      summary = `${visibleLayers} 层 · 已登记 ${registeredCount} 个 · 未登记 ${unmappedCount} 个 · ${graph.edges.length} 条连线`;
      if (graph.pruned_count > 0) summary += ` · 已剪除 ${graph.pruned_count} 条失效登记`;
      if (unmappedCount > shownUnmapped) {
        summary += ` · 另有 ${unmappedCount - shownUnmapped} 个未登记已折叠（可运行 /bbx-map 查看）`;
      }
      showNodeCount = registeredCount > shownRegistered;
    }
    if (showNodeCount) summary += `（图内展示 ${byId.size} 个）`;

    function renderHud(focus, traced) {
      if (!focus) {
        hud.replaceChildren(el('div', 'bbx-atlas-summary', summary));
        return;
      }
      const node = byId.get(focus);
      const details = el('div', 'bbx-atlas-details');
      const scope = el('div', 'bbx-atlas-clip');
      let responsibilities = `只管：${node.only_does || '—'} ｜ 不管：${node.never_does || '—'}`;
      if (isCodeOnly) responsibilities = '自动发现模块 · 尚未登记职责边界';
      else if (isHybrid && node.unmapped) responsibilities = '未登记新模块 · 尚未登记职责边界';
      scope.title = node.label + ' · ' + responsibilities;
      scope.append(el('span', 'bbx-atlas-focus-name', node.label), responsibilities);
      const meta = el('div', 'bbx-atlas-meta');
      meta.append(el('span', '', `↑${traced.up.size - 1} ↓${traced.down.size - 1}`));
      if (node.path) {
        const path = el('span', 'bbx-atlas-clip', '· ' + node.path);
        path.title = node.path;
        meta.append(path);
      }
      details.append(scope, meta);
      hud.replaceChildren(details);
      if (node.active_goal) {
        const goal = el('div', 'bbx-atlas-goal');
        goal.append(mark('squad', true), el('span', '', '编队在途：' + node.active_goal));
        hud.append(goal);
      }
    }

    function draw(focus, traced) {
      const ranked = routes.map((route) => {
        const up = traced.upE.get(route.index) ?? Infinity;
        const down = traced.downE.get(route.index) ?? Infinity;
        return { ...route, type: up <= down ? 'up' : 'down', hop: Math.min(up, down) };
      }).sort((a, b) => b.hop - a.hop);
      const drawing = doc.createDocumentFragment();
      for (const { path, start, type, hop } of ranked) {
        const active = Number.isFinite(hop);
        const kind = active ? type : focus ? 'faint' : 'base';
        const color = edgeStyle[kind].color;
        const stroke = {
          d: path, fill: 'none', stroke: color, 'stroke-linecap': 'round',
          'marker-end': `url(#${markerPrefix}${kind})`,
        };
        const width = active ? (hop === 1 ? 2.4 : 1.6) : focus ? 1 : 1.5;
        const opacity = active ? (hop === 1 ? 1 : .72) : focus ? .12 : .55;
        if (hop === 1) {
          drawing.append(svg('path', { ...stroke, 'stroke-width': width, 'stroke-opacity': .28 }));
          stroke.class = 'bbx-atlas-flow';
        }
        drawing.append(svg('path', { ...stroke, 'stroke-width': width, 'stroke-opacity': opacity }));
        if (active || !focus) {
          drawing.append(svg('circle', {
            cx: start[0], cy: start[1], r: active ? (hop === 1 ? 3 : 2.2) : 2, fill: color, 'fill-opacity': opacity,
          }));
        }
      }
      lines.replaceChildren(drawing);
    }

    function apply() {
      const focus = hovered ?? mount.selected;
      const traced = trace(graph, focus);
      for (const [id, pill] of pills) {
        const distance = Math.min(traced.up.get(id) ?? Infinity, traced.down.get(id) ?? Infinity);
        pill.classList.toggle('focus', id === focus);
        pill.classList.toggle('dim', focus !== null && distance === Infinity);
        pill.classList.toggle('far', distance >= 2 && Number.isFinite(distance));
        pill.setAttribute('aria-pressed', String(id === mount.selected));
      }
      renderHud(focus, traced);
      draw(focus, traced);
    }

    function layout() {
      const width = root.getBoundingClientRect().width;
      if (!width) return;
      shell.classList.toggle('bbx-atlas-narrow', width < 480);
      const stageRect = stage.getBoundingClientRect();
      const relative = ({ left, right, top, bottom }) => ({
        left: left - stageRect.left, right: right - stageRect.left,
        top: top - stageRect.top, bottom: bottom - stageRect.top,
        cx: (left + right) / 2 - stageRect.left, cy: (top + bottom) / 2 - stageRect.top,
      });
      const rowBoxes = rows.map(({ row, wrap }) => ({
        ...relative(row.getBoundingClientRect()), wrapLeft: relative(wrap.getBoundingClientRect()).left, boxes: [],
      }));
      const boxes = new Map();
      for (const { id, layer: layerId } of stageGraph.nodes) {
        const layer = indices.get(layerId);
        const box = { ...relative(pills.get(id).getBoundingClientRect()), layer };
        boxes.set(id, box);
        rowBoxes[layer].boxes.push(box);
      }
      rows.forEach(({ lane }, i) => {
        const { top, bottom } = rowBoxes[i];
        lane.style.top = top + 'px';
        lane.style.height = bottom - top + 'px';
      });
      routes = routeEdges(stageGraph, rowBoxes, boxes, stageRect.width);
      const focus = hovered ?? mount.selected;
      draw(focus, trace(graph, focus));
    }

    shell.addEventListener('click', () => {
      mount.selected = hovered = null;
      apply();
    });
    apply();
    layout();
    if (view?.ResizeObserver) {
      observer = new view.ResizeObserver(() => {
        if (!frame) frame = view.requestAnimationFrame(() => {
          frame = 0;
          layout();
        });
      });
      observer.observe(root);
      observer.observe(stage);
    }
  }

  function exportHtml(graph) {
    const data = JSON.stringify(graph ?? null).replace(/</g, '\\u003c');
    return `<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>黑盒地图<\/title>
<style>
  :root {
    color-scheme: light dark;
    --background: Canvas; --card: Canvas; --foreground: CanvasText; --muted-foreground: GrayText;
    --secondary: color-mix(in srgb, var(--foreground) 6%, var(--card));
    --border: color-mix(in srgb, var(--foreground) 16%, var(--card));
    --primary: light-dark(#2563eb, #60a5fa); --success: light-dark(#059669, #34d399);
  }
  body { background: var(--background); margin: 16px; font-family: system-ui, sans-serif; }
<\/style>
<main id="atlas" aria-label="黑盒地图"><\/main>
<script>
(${bbxAtlasModule.toString()})()
window.BBXAtlas.render(document.getElementById('atlas'), ${data});
<\/script>
<\/html>`;
  }

  window.BBXAtlas = { render, exportHtml, trace, corridorCounts };
}
bbxAtlasModule();
