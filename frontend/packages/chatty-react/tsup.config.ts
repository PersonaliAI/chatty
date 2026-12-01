import { defineConfig } from "tsup";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const packageDir = path.dirname(fileURLToPath(import.meta.url));
const frontendNodeModulesCandidate = path.resolve(packageDir, "../../node_modules");
const reactNodeModules = fs.existsSync(path.join(frontendNodeModulesCandidate, "react"))
  ? frontendNodeModulesCandidate
  : path.resolve(packageDir, "node_modules");

export default defineConfig([
  // 1. Standalone IIFE bundle for widget.js Shadow DOM (isolated from npm dist/)
  {
    entry: {
      "chatty-app": "src/standalone.tsx",
    },
    outDir: "dist-standalone",
    clean: true,
    format: ["iife"],
    sourcemap: false,
    minify: true,
    platform: "browser",
    define: {
      "process.env.NODE_ENV": '"production"',
    },
    // Keep a single canonical React path so LiveKit hooks inside the IIFE
    // never bind to a duplicate React dispatcher.
    esbuildOptions: (options) => {
      options.alias = {
        ...(options.alias ?? {}),
        "@": path.resolve(packageDir, "../../src"),
        react: path.join(reactNodeModules, "react"),
        "react/jsx-runtime": path.join(reactNodeModules, "react/jsx-runtime.js"),
        "react/jsx-dev-runtime": path.join(reactNodeModules, "react/jsx-dev-runtime.js"),
        "react/compiler-runtime": path.join(reactNodeModules, "react/compiler-runtime.js"),
        "react-dom": path.join(reactNodeModules, "react-dom"),
        "react-dom/client": path.join(reactNodeModules, "react-dom/client.js"),
      };
    },
    noExternal: [/.*/],
    onSuccess: async () => {
      const srcJs = path.resolve(packageDir, "dist-standalone/chatty-app.global.js");
      const destJs = path.resolve(packageDir, "../../public/chatty-app.js");
      if (fs.existsSync(srcJs)) {
        fs.copyFileSync(srcJs, destJs);
      }
      const srcCss = path.resolve(packageDir, "dist-standalone/chatty-app.css");
      const destCss = path.resolve(packageDir, "../../public/chatty-app.css");
      if (fs.existsSync(srcCss)) {
        fs.copyFileSync(srcCss, destCss);
      }
    },
  },
  // 2. Official React library package with tree-shakable subpath exports
  {
    entry: {
      index: "src/index.ts",
      voice: "src/voice.ts",
      chat: "src/chat.ts",
      cards: "src/cards.ts",
    },
    outDir: "dist",
    format: ["esm", "cjs"],
    dts: true,
    sourcemap: true,
    splitting: true,
    treeshake: false,
    clean: true,
    minify: false,
    external: [
      "react",
      "react-dom",
      "@livekit/components-react",
      "@livekit/components-styles",
      "livekit-client",
    ],
    esbuildOptions: (options) => {
      options.alias = {
        ...(options.alias ?? {}),
        "@": path.resolve(packageDir, "../../src"),
      };
    },
    onSuccess: async () => {
      const distVoiceCss = path.resolve(packageDir, "dist/voice.css");
      const distStylesCss = path.resolve(packageDir, "dist/styles.css");
      if (fs.existsSync(distVoiceCss)) {
        fs.copyFileSync(distVoiceCss, distStylesCss);
      } else {
        const srcVoiceCss = path.resolve(packageDir, "src/voice-agent.css");
        if (fs.existsSync(srcVoiceCss)) {
          fs.copyFileSync(srcVoiceCss, distStylesCss);
        }
      }
    },
  },
]);
