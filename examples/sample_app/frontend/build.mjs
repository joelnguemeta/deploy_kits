import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const rootDir = process.cwd();
const srcEntry = path.join(rootDir, "src", "app.js");
const htmlTemplate = path.join(rootDir, "index.html");
const distDir = path.join(rootDir, "dist");
const assetsDir = path.join(distDir, "assets");

if (!fs.existsSync(srcEntry)) {
  console.error(`Build failed: missing entrypoint ${srcEntry}`);
  process.exit(1);
}
if (!fs.existsSync(htmlTemplate)) {
  console.error(`Build failed: missing template ${htmlTemplate}`);
  process.exit(1);
}

const source = fs.readFileSync(srcEntry, "utf8");
const hash = crypto.createHash("sha256").update(source).digest("hex").slice(0, 8);
const bundleName = `app-${hash}.js`;

fs.rmSync(distDir, { recursive: true, force: true });
fs.mkdirSync(assetsDir, { recursive: true });
fs.writeFileSync(path.join(assetsDir, bundleName), source, "utf8");

const renderedHtml = fs
  .readFileSync(htmlTemplate, "utf8")
  .replace("__BUNDLE_FILENAME__", bundleName);
fs.writeFileSync(path.join(distDir, "index.html"), renderedHtml, "utf8");

console.log(`Frontend build succeeded: dist/index.html + dist/assets/${bundleName}`);
