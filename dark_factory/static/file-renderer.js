"use strict";

const sourceLanguage = {
  rs: "rust", py: "python", js: "javascript", mjs: "javascript", cjs: "javascript",
  ts: "typescript", tsx: "typescript", jsx: "javascript", sh: "bash", bash: "bash",
  zsh: "bash", json: "json", jsonl: "json", toml: "ini", ini: "ini", yaml: "yaml",
  yml: "yaml", html: "xml", xml: "xml", svg: "xml", css: "css", scss: "scss",
  c: "c", h: "c", cpp: "cpp", cc: "cpp", hpp: "cpp", cs: "csharp",
  go: "go", java: "java", kt: "kotlin", rb: "ruby", php: "php", lua: "lua",
  jl: "julia", ps1: "powershell", psm1: "powershell", sql: "sql", md: "markdown", markdown: "markdown", r: "r", swift: "swift",
  diff: "diff", patch: "diff", makefile: "makefile", dockerfile: "dockerfile",
};

function highlightLanguage(path) {
  const name = path.split("/").at(-1).toLowerCase();
  return sourceLanguage[name] || sourceLanguage[name.split(".").at(-1)] || "";
}

function highlightText(text, language) {
  if (language && text.length <= 512 * 1024 && window.hljs?.getLanguage(language)) {
    try { return hljs.highlight(text, {language, ignoreIllegals: true}).value; }
    catch { /* Unknown or malformed code remains readable as text. */ }
  }
  return null;
}

function sourceView(text, language) {
  const pre = document.createElement("pre");
  pre.className = "file-source";
  pre.tabIndex = 0;
  const code = document.createElement("code");
  const highlighted = highlightText(text, language);
  if (highlighted === null) code.textContent = text;
  else code.innerHTML = highlighted; // Highlight.js escapes all original code.
  pre.append(code);
  return pre;
}

const isMarkdown = (path) => /\.(md|markdown)$/i.test(path) || /(?:^|\/)readme$/i.test(path);

let diagramRenderer;
let diagramId = 0;
const pendingDiagrams = new Map();
const diagramRenders = new WeakMap();
document.addEventListener("dashboard-theme-change", () => {
  document.querySelectorAll(".file-diagram").forEach((figure) => diagramRenders.get(figure)?.());
});
function createDiagramRenderer() {
  if (diagramRenderer) return diagramRenderer;
  const frame = document.createElement("iframe");
  frame.className = "diagram-renderer";
  frame.title = "Isolated diagram renderer";
  frame.sandbox = "allow-scripts";
  frame.tabIndex = -1;
  frame.setAttribute("aria-hidden", "true");
  const ready = new Promise((resolve) => frame.addEventListener("load", resolve, {once: true}));
  frame.src = "/diagram.html";
  document.body.append(frame);
  window.addEventListener("message", (event) => {
    if (event.source !== frame.contentWindow || event.origin !== "null"
        || event.data?.type !== "diagram-result") return;
    const pending = pendingDiagrams.get(event.data.id);
    if (pending) pending(event.data);
  });
  diagramRenderer = {frame, ready};
  return diagramRenderer;
}

function diagramFigure(source) {
  const figure = document.createElement("figure");
  figure.className = "file-diagram";
  const status = document.createElement("p");
  status.className = "task-meta";
  status.textContent = "Diagram will render when visible.";
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = "Mermaid source";
  details.append(summary, sourceView(source, ""));
  figure.append(status, details);
  let currentRender = 0;
  const render = async () => {
    const theme = document.documentElement.dataset.theme === "dark" ? "dark" : "light";
    const renderId = ++currentRender;
    status.textContent = "Rendering diagram…";
    const {frame, ready} = createDiagramRenderer();
    const id = ++diagramId;
    let timeout;
    const response = new Promise((resolve) => {
      pendingDiagrams.set(id, resolve);
      timeout = setTimeout(() => resolve({error: "Diagram render timed out."}), 15000);
    });
    await ready;
    if (!figure.isConnected || currentRender !== renderId) { clearTimeout(timeout); pendingDiagrams.delete(id); return; }
    frame.contentWindow.postMessage({type: "render-diagram", id, source, theme}, "*");
    const result = await response;
    clearTimeout(timeout);
    pendingDiagrams.delete(id);
    if (!figure.isConnected || currentRender !== renderId) return;
    if (result.svg && result.svg.length <= 2 * 1024 * 1024) {
      // The browser's image context disables scripting and external resources.
      const image = document.createElement("img");
      image.alt = "Rendered Mermaid diagram";
      image.dataset.theme = theme;
      if (Number.isFinite(result.width) && result.width > 0) image.width = Math.min(1800, Math.ceil(result.width));
      const url = URL.createObjectURL(new Blob([result.svg], {type: "image/svg+xml"}));
      image.onload = () => URL.revokeObjectURL(url);
      image.onerror = () => {
        URL.revokeObjectURL(url);
        if (currentRender === renderId) status.textContent = "Diagram image unavailable; view its source below.";
      };
      image.src = url;
      status.replaceChildren(image);
    } else {
      status.textContent = result.error || "Diagram unavailable.";
      details.open = true;
    }
  };
  const observer = new IntersectionObserver((entries) => {
    if (entries.some((entry) => entry.isIntersecting)) {
      observer.disconnect();
      diagramRenders.set(figure, render);
      render();
    }
  }, {rootMargin: "160px"});
  observer.observe(figure);
  return figure;
}

function relativeProjectPath(current, target) {
  if (!target || /^(?:[a-z][a-z0-9+.-]*:|[\\/]|#)/i.test(target) || target.includes("?")) return null;
  try {
    const chunks = decodeURIComponent(target.split("#")[0]).split("/");
    const stack = current.split("/").slice(0, -1);
    for (const chunk of chunks) {
      if (chunk === "..") { if (!stack.length) return null; stack.pop(); }
      else if (chunk && chunk !== ".") stack.push(chunk);
    }
    const path = stack.join("/");
    return path && !path.includes("\\") ? path : null;
  } catch { return null; }
}

function renderReadme(text, path, imageUrl, navigateFile) {
  const markdown = markdownit({html: false, linkify: false, typographer: false});
  const diagrams = [];
  const escape = markdown.utils.escapeHtml;
  // Only same-project immutable image paths can initiate a resource request.
  markdown.renderer.rules.image = (tokens, idx, options, env, self) => {
    const token = tokens[idx];
    const target = relativeProjectPath(path, token.attrGet("src"));
    const alt = self.renderInlineAsText(token.children, options, env);
    const url = target && imageUrl?.(target);
    return url ? '<img class="readme-image" loading="lazy" src="' + escape(url) + '" alt="' + escape(alt) + '">'
      : '<span class="task-meta">[Image: ' + escape(alt) + ']</span>';
  };
  markdown.renderer.rules.link_open = (tokens, idx) => {
    const target = relativeProjectPath(path, tokens[idx].attrGet("href"));
    return target && navigateFile ? '<a href="#" data-project-link="' + escape(target) + '">' : '<span class="readme-reference">';
  };
  markdown.renderer.rules.link_close = (tokens, idx) => {
    // Find the matching opener; markdown-it does not permit nested links.
    for (let i = idx - 1; i >= 0; i--) {
      if (tokens[i].type === "link_open") {
        return relativeProjectPath(path, tokens[i].attrGet("href")) && navigateFile ? "</a>" : "</span>";
      }
    }
    return "</span>";
  };
  markdown.renderer.rules.fence = (tokens, idx) => {
    const token = tokens[idx];
    const language = token.info.split(/\s/)[0].toLowerCase();
    if (language === "mermaid") {
      const position = diagrams.push(token.content) - 1;
      return '<div data-diagram="' + position + '"></div>';
    }
    return '<pre class="file-source" tabindex="0"><code>' +
      (highlightText(token.content, language) ?? escape(token.content)) + "</code></pre>";
  };
  const article = document.createElement("article");
  article.className = "readme-preview";
  article.innerHTML = markdown.render(text); // HTML input disabled; generated tags and attributes are escaped.
  article.querySelectorAll("[data-diagram]").forEach((el) => el.replaceWith(diagramFigure(diagrams[Number(el.dataset.diagram)])));
  article.querySelectorAll("[data-project-link]").forEach((el) => {
    el.addEventListener("click", (event) => {
      event.preventDefault();
      navigateFile(el.dataset.projectLink);
    });
  });
  return article;
}
