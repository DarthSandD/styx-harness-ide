// Copy offline editor and terminal assets from node_modules into
// desktop/vendor so packaged builds match source without network.
"use strict";
const fs = require("fs");
const path = require("path");
const root = path.join(__dirname, "..");
function copy(src, dest) {
  if (!fs.existsSync(src)) {
    console.error("vendor: missing " + src + " (run npm install in desktop/ first)");
    process.exit(1);
  }
  fs.mkdirSync(path.dirname(dest), { recursive: true });
  fs.cpSync(src, dest, { recursive: true });
  console.log("vendor: " + path.relative(root, dest));
}
copy(path.join(root, "node_modules/monaco-editor/min/vs"),
     path.join(root, "vendor/monaco/vs"));
copy(path.join(root, "node_modules/@xterm/xterm/lib/xterm.mjs"),
     path.join(root, "vendor/xterm/xterm.mjs"));
copy(path.join(root, "node_modules/@xterm/xterm/css/xterm.css"),
     path.join(root, "vendor/xterm/xterm.css"));
copy(path.join(root, "node_modules/@xterm/addon-fit/lib/addon-fit.mjs"),
     path.join(root, "vendor/xterm/addon-fit.mjs"));
