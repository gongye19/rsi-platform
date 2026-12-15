import { readFileSync, writeFileSync } from "node:fs";

// The Bun entry point uses local bundles. Inline them for opening the prototype from disk.
const path = filename => new URL(`./out/${filename}`, import.meta.url);
const html = readFileSync(path("index.html"), "utf8");
let cssFound = false;
let scriptFound = false;
const standalone = html.replace(/<link rel="stylesheet"[^>]*href="\.\/([^"/]+\.css)"[^>]*>/, (_, filename) => {
  cssFound = true;
  const css = readFileSync(path(filename), "utf8").replace(/<\/style/gi, "<\\/style");
  return `<style>${css}</style>`;
}).replace(/<script type="module"[^>]*src="\.\/([^"/]+\.js)"[^>]*><\/script>/, (_, filename) => {
  scriptFound = true;
  const script = readFileSync(path(filename), "utf8").replace(/<\/script/gi, "<\\/script");
  return `<script type="module">${script}</script>`;
});
if (!cssFound || !scriptFound) throw new Error("Standalone preview expected one local CSS and JS bundle");
writeFileSync(path("prototype.html"), standalone);
