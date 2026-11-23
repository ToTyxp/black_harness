/**
 * Blackbox atlas renderer shared by the BBX Control sidecar and the pane snapshot.
 * Everything lives inside bbxAtlasModule so exportHtml() can embed its own source.
 */
function bbxAtlasModule() {
  function render(root, graph) {
    root.replaceChildren();
    const count = (graph && Array.isArray(graph.nodes)) ? graph.nodes.length : 0;
    root.textContent = count ? `${count} 个模块` : '';
  }

  function exportHtml() {
    return '';
  }

  window.BBXAtlas = { render, exportHtml };
}
bbxAtlasModule();
