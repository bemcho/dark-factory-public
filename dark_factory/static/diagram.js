"use strict";

// This page runs with an opaque sandbox origin and no network connections.
// Only the monitor's parent supplies text. It receives an inert SVG image,
// never a live HTML/SVG DOM or executable callbacks.
const diagramConfig = {
  startOnLoad: false, securityLevel: "strict", htmlLabels: false,
  fontFamily: "system-ui, sans-serif",
  maxTextSize: 12000, maxEdges: 160,
};
let nextDiagram = Promise.resolve();
let diagramSequence = 0;
window.addEventListener("message", (event) => {
  if (event.source !== parent || !event.data || event.data.type !== "render-diagram") return;
  const {id, source, theme} = event.data;
  nextDiagram = nextDiagram.then(async () => {
    try {
      if (typeof source !== "string" || source.length > 12000 || /%%\s*\{|^\s*---/m.test(source)) {
        throw new Error("Diagram is too large or contains custom configuration.");
      }
      mermaid.initialize({...diagramConfig, theme: theme === "dark" ? "dark" : "default"});
      const result = await mermaid.render("diagram-" + (++diagramSequence), source);
      const svg = result.svg;
      const viewBox = /\bviewBox="([^"]+)"/.exec(svg)?.[1].split(/\s+/).map(Number);
      const width = viewBox?.[2];
      if (svg.length > 2 * 1024 * 1024) throw new Error("Rendered diagram is too large.");
      parent.postMessage({type: "diagram-result", id, svg, width}, event.origin);
    } catch {
      parent.postMessage({type: "diagram-result", id, error: "Diagram unavailable; view its source below."}, event.origin);
    } finally {
      document.body.replaceChildren();
    }
  });
});
